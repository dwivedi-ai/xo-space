"""OpenCode's providers-status: the OpenCode account tile and one tile per saved local server."""

from __future__ import annotations

import asyncio
from typing import Any

from app.agents.opencode import local_models
from app.agents.opencode.lifecycle import landed, workspace
from app.agents.shared.providers_status import leaf_enabled, read_xo_models

_AGENT = "opencode"


def _oauth() -> dict[str, dict]:
    if not leaf_enabled(read_xo_models(_AGENT), "oauth", _AGENT):
        return {}
    return {_AGENT: {"connected": landed(), "label": workspace()}}


async def get_providers_status() -> dict[str, Any]:
    oauth = await asyncio.to_thread(_oauth)         # xo.json and OpenCode's database are files: read off the loop
    tiles = {name: {"connected": fix is None, "label": name.removeprefix("xo-")}
             for name, fix in (await local_models.fixes()).items()}
    return {"agent": _AGENT, "oauth": oauth, "api_keys": tiles}


__all__ = ["get_providers_status"]
