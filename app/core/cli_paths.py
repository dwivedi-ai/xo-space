"""Where two of the coding CLIs are, for ``GET /health``, ``GET /debug/ai-auth`` and the start-up lines.

These names belong in the agents' own folders; until they are there, this is
the only file of ``app/`` that has them, besides the two endpoints.
"""

from __future__ import annotations

import os
import shutil

from app.core.config import IS_LOCAL_STAGE


# Resolve runtime paths using stage-aware defaults.
def _resolve_cli_path(env_var: str, default_cmd: str, beta_default: str) -> str:
    configured = (os.getenv(env_var, "") or "").strip()
    if configured:
        if IS_LOCAL_STAGE and os.path.isabs(configured) and not os.path.exists(configured):
            print(
                f"⚠️ {env_var} points to missing path: {configured}. "
                f"Falling back to '{default_cmd}' from PATH."
            )
        elif IS_LOCAL_STAGE:
            return configured
        else:
            return configured

    if IS_LOCAL_STAGE:
        discovered = shutil.which(default_cmd)
        if discovered:
            return discovered
        return default_cmd

    return beta_default


# Claude Code CLI path
CLAUDE_CLI_PATH = _resolve_cli_path(
    env_var="CLAUDE_CLI_PATH",
    default_cmd="claude",
    beta_default="/home/coder/.local/bin/claude",
)
# Codex CLI path
CODEX_CLI_PATH = _resolve_cli_path(
    env_var="CODEX_CLI_PATH",
    default_cmd="codex",
    beta_default="codex",
)


def say() -> None:
    """Their part of what the log says at the start."""
    print(f"   Claude CLI: {CLAUDE_CLI_PATH}")
    print(f"   Codex CLI: {CODEX_CLI_PATH}")
    print("   Skills: .agents/skills + AGENTS.md (Codex-native)")
