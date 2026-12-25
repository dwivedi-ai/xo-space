"""
Channel provisioning endpoints.

The onboarding "Channels" step (and later the Settings → Channels tab) POSTs
a platform id + bot tokens here. This module:

1. Upserts the platform's tokens into the active agent's env file
   (line-level, comment-preserving) via `agent_env.upsert_env_entry`.
2. Asks the active agent, through its ``channels`` capability, to set the
   platform up with its own commands. That runs as a **background task**:
   the handler does not wait on the CLI. This mirrors the provider-key flow
   and keeps the UI responsive. An agent without the capability, or a
   platform without commands, needs nothing more than the tokens.
3. Returns `{ok: true, restart_required: true}` once the env-file write
   succeeds, so the frontend can flip the row to Connected and show the
   gateway-restart notice immediately.

Recipes (fields, defaults, an agent's own commands) are sourced from
`config/agents/<agent>.json` → `channels.*`, not hardcoded here.
"""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from services.cowork_agent.adapters.loader import try_load_capability
from services.cowork_agent.registry.agent_registry import get_active_agent
from services.cowork_agent.registry.agent_env import upsert_env_entry

router = APIRouter()


@router.post("/api/channels/add")
async def add_channel(request: Request):
    """Onboarding + Settings → Channels target.

    Body: `{platform: "slack"|"telegram"|"discord", <tokens>...}`. Writes
    tokens to the agent's env file synchronously, then (if the platform has
    a CLI recipe) has the agent start its set-up commands and returns immediately with
    `restart_required: true` so the UI can show the gateway-restart notice.
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON body"})

    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"detail": "Body must be an object"})

    platform = (body.get("platform") or "").strip().lower()
    recipe = get_active_agent().channels.get(platform)
    if recipe is None:
        return JSONResponse(
            status_code=400,
            content={"detail": f"Unsupported platform: {platform or '(missing)'}"},
        )

    # Collect + validate every required token before touching disk — we don't
    # want to write half the .env, then fail on a missing second token.
    # Fields not supplied in the body fall back to the manifest's ``defaults``
    # map so the FE form doesn't have to collect knobs like ``allowed_users``
    # (which the manifest defaults to ``*``). To restrict access, edit the
    # default in the active agent's ``config/agents/<agent>/manifest.json``.
    defaults = recipe.get("defaults") or {}
    to_upsert: list[tuple[str, str]] = []
    for field, env_key in (recipe.get("fields") or {}).items():
        value = (body.get(field) or "").strip() if isinstance(body.get(field), str) else ""
        if not value:
            fallback = defaults.get(field)
            if isinstance(fallback, str) and fallback:
                value = fallback
        if not value:
            return JSONResponse(
                status_code=400,
                content={"detail": f"{platform} is missing required field: {field}"},
            )
        to_upsert.append((env_key, value))

    try:
        for env_key, value in to_upsert:
            upsert_env_entry(env_key, value)
    except Exception as e:  # noqa: BLE001 — surface the real reason
        return JSONResponse(
            status_code=500,
            content={"detail": f"Failed to write env file: {e}"},
        )

    agent_channels = try_load_capability("channels")
    if agent_channels is None or not agent_channels.start_provisioning(platform, recipe):
        return {
            "ok": True,
            "platform": platform,
            "restart_required": False,
            "provisioning": "skipped",
            "detail": f"{platform} token saved. Config automation not configured yet.",
        }

    return {
        "ok": True,
        "platform": platform,
        "restart_required": True,
        "provisioning": "started",
    }
