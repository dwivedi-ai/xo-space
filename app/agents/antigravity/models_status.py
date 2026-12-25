"""
Antigravity (agy) models-status view — the "not logged in" surface.

Mirrors claude_code's ``models_status`` (``{default, models:[{id, status}]}``),
but the source of truth is the **OAuth token file**, not ``claude auth status
--json`` — agy exposes no auth CLI. ``loggedIn`` truthiness → ``status``:
usable token → ``"ok"``, otherwise → ``"error"``. The frontend reads this
(mirrored into xo.json under ``models.status``) and shows the connect / logged-out
affordance exactly as it does for claude_code.
"""
from __future__ import annotations

import asyncio
from typing import Any

from app.agents.antigravity.lifecycle.login import logged_in
from app.agents.shared.cli_status import login_view
from app.agents.shared.cli_status import CliStatusError  # re-exported for symmetry

_MODEL_ID = "antigravity/gemini-3-5-flash-medium"


def build_status_view(logged_in: bool) -> dict[str, Any]:
    """The common ``{default, models}`` envelope for this login state."""
    return login_view(_MODEL_ID, logged_in)


async def get_models_status(timeout: float | None = None) -> dict[str, Any]:
    """agy's own answer (``agy login --status``), kept until its login files move."""
    return build_status_view(await asyncio.to_thread(logged_in))


__all__ = ["CliStatusError", "build_status_view", "get_models_status"]
