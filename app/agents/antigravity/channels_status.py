"""
Antigravity (agy) channels-status view.

agy has no messaging channels (``channels.enabled = false`` in the static
defaults). Like claude_code, this returns the empty openclaw-shaped envelope so
xo.json's ``channels.status`` slot is still populated with a valid payload and
the unified route treats every agent uniformly.
"""
from __future__ import annotations

from typing import Any

from app.agents.shared.cli_status import CliStatusError, no_channels_view

build_status_view = no_channels_view


async def get_channels_status(timeout: float | None = None) -> dict[str, Any]:
    return build_status_view()


__all__ = ["CliStatusError", "build_status_view", "get_channels_status"]
