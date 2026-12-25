"""``GET /debug/ai-auth``: which AI sign-in the server's environment holds (never its value)."""

from __future__ import annotations

import os
from typing import Any, Dict

from fastapi import APIRouter

from app.core.cli_paths import CLAUDE_CLI_PATH
from app.core.config import STAGE

router = APIRouter()


def _claude_auth_debug_snapshot() -> Dict[str, Any]:
    """
    Return a safe, non-secret snapshot of Claude auth-related environment state.
    """
    claude_oauth_token = (os.getenv("CLAUDE_CODE_OAUTH_TOKEN", "") or "").strip()
    anthropic_api_key = (os.getenv("ANTHROPIC_API_KEY", "") or "").strip()
    anthropic_oauth_api_key = (os.getenv("ANTHROPIC_OAUTH_API_KEY", "") or "").strip()

    has_claude_oauth = bool(claude_oauth_token)
    has_anthropic_api = bool(anthropic_api_key)
    has_anthropic_oauth_api = bool(anthropic_oauth_api_key)

    present_sources = []
    if has_claude_oauth:
        present_sources.append("CLAUDE_CODE_OAUTH_TOKEN")
    if has_anthropic_oauth_api:
        present_sources.append("ANTHROPIC_OAUTH_API_KEY")
    if has_anthropic_api:
        present_sources.append("ANTHROPIC_API_KEY")

    if has_claude_oauth:
        likely_source = "CLAUDE_CODE_OAUTH_TOKEN"
    elif has_anthropic_oauth_api:
        likely_source = "ANTHROPIC_OAUTH_API_KEY"
    elif has_anthropic_api:
        likely_source = "ANTHROPIC_API_KEY"
    else:
        likely_source = "none_detected"

    return {
        "env_presence": {
            "CLAUDE_CODE_OAUTH_TOKEN": has_claude_oauth,
            "ANTHROPIC_OAUTH_API_KEY": has_anthropic_oauth_api,
            "ANTHROPIC_API_KEY": has_anthropic_api,
        },
        "present_sources": present_sources,
        "multiple_sources_set": len(present_sources) > 1,
        "likely_auth_source": likely_source,
    }


@router.get("/debug/ai-auth")
async def debug_ai_auth():
    """Debug endpoint to inspect effective AI auth configuration (safe output)."""
    snapshot = _claude_auth_debug_snapshot()
    return {
        "stage": STAGE,
        "claude_cli": CLAUDE_CLI_PATH,
        "auth_debug": snapshot,
        "note": (
            "Secrets are never returned. This is a best-effort hint based on server env; "
            "CLI internals may apply their own precedence."
        ),
    }
