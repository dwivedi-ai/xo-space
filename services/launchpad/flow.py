"""What flow.json says: the steps, the failures and what to do about them, the timeouts."""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
FLOW_PATH = HERE / "flow.json"


# ── the flow ─────────────────────────────────────────────────────────────────

@functools.lru_cache(maxsize=1)
def flow() -> dict[str, Any]:
    return json.loads(FLOW_PATH.read_text(encoding="utf-8"))


def action(code: str) -> str:
    """What the panel offers for an error or decision (flow.json ``failures``)."""
    return flow()["failures"].get(code, {}).get("action", "manual")


def step_title(step_id: str) -> str:
    return next((s["title"] for s in flow()["steps"] if s["id"] == step_id), step_id)


def timeout(name: str) -> float:
    return float(flow()["timeouts"][name])


def poll_seconds(name: str = "poll_seconds") -> float:
    """How long to wait between two looks: GitHub's ``poll_seconds``, or
    Launchpad's ``release_poll_seconds`` (cheaper, so more often)."""
    override = os.environ.get("LAUNCHPAD_POLL_SECONDS", "").strip()
    try:
        return max(0.01, float(override)) if override else timeout(name)
    except ValueError:
        return timeout(name)


#: Where the GitHub token came from (set by the server): connections, gh or env.
SOURCE_WORDS = {"connections": "Connections", "gh": "this machine's gh login", "env": "the Space's environment"}


def github_source() -> str:
    return os.environ.get("LAUNCHPAD_GITHUB_SOURCE") or "connections"


def github_fix(code: str) -> str | None:
    """A gh login is fixed with gh itself (or replaced by connecting GitHub)."""
    if github_source() == "gh" and code == "github_workflow_scope":
        return ("Run `gh auth refresh -h github.com -s workflow` on this machine, or connect GitHub in "
                "Connections (its sign-in asks for the workflow scope).")
    if github_source() == "gh" and code == "github_token_invalid":
        return "Run `gh auth login` on this machine again, or connect GitHub in Connections."
    return None


def github_api() -> str:
    return (os.environ.get("LAUNCHPAD_GITHUB_API") or "https://api.github.com").rstrip("/")


def github_git() -> str:
    """Where repos are pushed and fetched: ``<base>/<owner>/<repo>.git``."""
    return (os.environ.get("LAUNCHPAD_GITHUB_GIT") or "https://github.com").rstrip("/")


def repo_web_url(full: str) -> str:
    """The repo's address as Launchpad and people know it."""
    return f"https://github.com/{full}"


def repo_git_url(full: str) -> str:
    return f"{github_git()}/{full}.git"
