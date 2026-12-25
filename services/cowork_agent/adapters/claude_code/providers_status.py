"""
Claude-code providers-status adapter.

The Anthropic key and the Claude subscription login are two *mutually exclusive*
ways the CLI can be authenticated, and it only ever resolves to one at a time.
Rather than checking each independently (which lights both tiles at once when an
``ANTHROPIC_API_KEY`` is merely present), we run ``claude auth status`` **once**
and route by the auth method the CLI actually resolved to:

- ``apiKeySource == "ANTHROPIC_API_KEY"``  → the Anthropic **API key** tile.
- logged in by any other method (``claude.ai`` login, oauth token) → the
  **Claude Code** oauth tile.

Crucially the probe runs with the **same environment the chat subprocess uses**
(``Adapter.cli_env()``), not the raw process env. The chat path drops a shadowed
``ANTHROPIC_API_KEY`` when a usable native login is present, so a subscription
login wins; if we probed the raw env instead, the tile would advertise a key the
CLI never actually uses. The tiles therefore reflect what chat will *actually*
resolve to, not everything configured. This stays presence-not-validity: a
logged-in-but-invalid credential still reads connected.

OpenAI is read from the process environment. OpenRouter is different: it is
configured by merging an ``env`` block into the CLI's own ``settings.json`` (see
``routers/cowork_agent/config.py`` + the manifest's
``providers.openrouter.settings_env``), so its presence is read back from that
settings file, not from the process env.
"""

from __future__ import annotations

import json
import os
import shutil
from typing import Any

from services.cowork_agent.adapters.claude_code.adapter import ClaudeCodeAdapter
from services.cowork_agent.providers_status_lib import build_providers_status
from services.cowork_agent.registry.agent_registry import get_agent
from services.cowork_agent.adapters.claude_code.settings_env import read_settings_env
from utils.commands import run

CLAUDE_BIN_ENV = "CLAUDE_CLI_PATH"
DEFAULT_CLAUDE_BIN = "claude"
DEFAULT_TIMEOUT_SECONDS = 10.0


async def claude_auth_status(
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    *,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run ``claude auth status --json`` once and return the parsed payload.

    Returns ``{}`` on any failure (binary missing, non-zero exit, timeout,
    malformed JSON) so callers can key off ``loggedIn`` / ``authMethod`` /
    ``apiKeySource`` without their own error handling. This drives a frontend
    tile, not an operational alert, so every failure degrades to "empty".

    ``env`` is the environment the probe subprocess runs with (``None`` inherits
    the current process env). Pass the *same* env the chat subprocess uses so the
    status reflects the auth the CLI will actually resolve to — e.g. an adapter
    that strips a shadowed ``ANTHROPIC_API_KEY`` when a native login is present
    must strip it here too, or the probe reports a key the CLI would never use.
    """
    binary = (os.getenv(CLAUDE_BIN_ENV, "") or "").strip() \
        or shutil.which(DEFAULT_CLAUDE_BIN) \
        or DEFAULT_CLAUDE_BIN
    if os.path.isabs(binary) and not os.path.isfile(binary):
        return {}
    res = await run([binary, "auth", "status", "--json"], env=env, timeout=timeout, separate_stderr=True)
    if not res.ok:
        return {}
    try:
        payload = json.loads(res.output or "{}")
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


async def oauth_connected(timeout: float = DEFAULT_TIMEOUT_SECONDS) -> bool:
    """Whether ``claude auth status --json`` reports a login that isn't ``ANTHROPIC_API_KEY``.

    Any failure path → False, on purpose. The frontend tile only cares
    whether the user is authenticated *right now*; if the binary is missing
    or the JSON is malformed we treat that as "not connected" rather than
    bubbling an error.
    """
    auth = await claude_auth_status(timeout)
    return bool(auth.get("loggedIn")) and auth.get("apiKeySource") != "ANTHROPIC_API_KEY"


def _openrouter_configured() -> bool:
    """True iff settings.json routes to OpenRouter with a non-empty auth token."""
    env = read_settings_env(get_agent("claude_code").config_file)
    base = (env.get("ANTHROPIC_BASE_URL") or "").lower()
    token = (env.get("ANTHROPIC_AUTH_TOKEN") or "").strip()
    return "openrouter" in base and bool(token)


async def get_providers_status() -> dict[str, Any]:
    auth = await claude_auth_status(env=ClaudeCodeAdapter({}).cli_env())
    logged_in = bool(auth.get("loggedIn"))
    via_api_key = (auth.get("apiKeySource") or "") == "ANTHROPIC_API_KEY"

    return await build_providers_status(
        "claude_code",
        anthropic_key_present=lambda: logged_in and via_api_key,
        openai_key_present=lambda: bool((os.environ.get("OPENAI_API_KEY") or "").strip()),
        openrouter_key_present=_openrouter_configured,
        oauth_present={"claude_code": logged_in and not via_api_key},
    )


__all__ = ["claude_auth_status", "get_providers_status", "oauth_connected"]
