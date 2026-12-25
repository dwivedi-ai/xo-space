"""
Shared building blocks for `/providers/status`.

Three things live here so the per-agent adapters can stay tiny:

1. ``read_xo_models`` — pulls the current ``models`` section out of xo.json
   (with a DEFAULTS fallback when the file is missing). The endpoint reports
   only on providers the manifest currently marks ``enabled: true``.

2. ``parse_env_file`` — reads the ``.env`` files that hold API keys.

3. ``build_providers_status`` — composes the response. Adapters pass callables
   that report whether each API key is present in *their* env source (an
   ``.env`` file of their own, or ``os.environ``). An OAuth tile belongs to the
   agent it is named after: the composer asks that agent's ``providers_status``
   (``oauth_connected()``), through the loader. Those probes are best-effort:
   any failure (binary missing, timeout, parse error) is ``connected: false``,
   since this endpoint drives a frontend tile, not an operational alert.
   Disabled providers are omitted from the response entirely; the frontend
   already drives section visibility off xo.json's `enabled` flags.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping

from services.cowork_agent.adapters.loader import try_load_capability
from services.cowork_agent.project_layout import xo_projects_root
from services.xo_manifest import build_static_manifest, own_oauth


# ── xo.json ──────────────────────────────────────────────────────────────────


def read_xo_models(agent: str) -> dict[str, Any]:
    """Return xo.json's ``models`` section; fall back to DEFAULTS for `agent`.

    The cascade rule (parent ``enabled=false`` → children false) is already
    applied to whatever is on disk, so callers can trust leaf flags directly.
    """
    try:
        path = xo_projects_root() / ".xo" / "xo.json"
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("models"), dict):
                return data["models"]
    except Exception:
        # Manifest unreadable — fall through to defaults so the endpoint
        # still returns *something* useful for the frontend.
        pass
    return build_static_manifest(agent).get("models", {})


def leaf_enabled(node: Any, *keys: str) -> bool:
    """Walk `node` via `keys`; return True iff the final dict has ``enabled: true``."""
    cur: Any = node
    for k in keys:
        if not isinstance(cur, dict):
            return False
        cur = cur.get(k)
    return bool(isinstance(cur, dict) and cur.get("enabled"))


# ── .env parsing ─────────────────────────────────────────────────────────────


def parse_env_file(path: Path) -> dict[str, str]:
    """Minimal ``KEY=value`` parser. Returns ``{}`` if the file is absent or unreadable.

    Written here instead of importing an agent's own helper, to keep the
    dependency arrows pointing one way.
    """
    out: dict[str, str] = {}
    if not path.exists():
        return out
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, val = stripped.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            out[key] = val
    return out


# ── Composer ─────────────────────────────────────────────────────────────────


async def build_providers_status(
    agent: str,
    *,
    anthropic_key_present: Callable[[], bool],
    openai_key_present: Callable[[], bool],
    openrouter_key_present: Callable[[], bool],
    oauth_present: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """Compose the ``/providers/status`` response for `agent`.

    The ``*_key_present`` callables let each adapter resolve keys from its
    own env source without this module knowing where that source lives.

    ``oauth_present`` holds the verdicts the calling adapter already has, by
    oauth key: one that has just asked its CLI hands its answer over instead of
    being asked again.
    """
    models = read_xo_models(agent)

    oauth: dict[str, dict] = {}
    own = own_oauth(agent)          # another runtime's tile comes from the advisory (routers/status/providers.py)
    for key in own:
        if not leaf_enabled(models, "oauth", key):
            continue
        if oauth_present is not None and key in oauth_present:
            oauth[key] = {"connected": bool(oauth_present[key])}
            continue
        ask = getattr(try_load_capability("providers_status", agent=key), "oauth_connected", None)
        if ask is not None:
            oauth[key] = {"connected": bool(await ask())}

    api_keys: dict[str, dict] = {}
    if leaf_enabled(models, "api_keys", "anthropic"):
        api_keys["anthropic"] = {"connected": bool(anthropic_key_present())}
    if leaf_enabled(models, "api_keys", "openai"):
        api_keys["openai"] = {"connected": bool(openai_key_present())}
    if leaf_enabled(models, "api_keys", "openrouter"):
        api_keys["openrouter"] = {"connected": bool(openrouter_key_present())}

    return {"agent": agent, "oauth": oauth, "api_keys": api_keys}


__all__ = [
    "build_providers_status",
    "leaf_enabled",
    "parse_env_file",
    "read_xo_models",
]
