"""``POST /gateway/restart``: restart the Space agent's own gateway."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.core.paths import agent_dir
from utils.commands import run

router = APIRouter()


@router.post("/gateway/restart")
async def gateway_restart():
    """Restart the active agent's gateway via its ``config/agents/<agent>/agent.sh``.

    Resolves the script from ``space_agent()`` rather than hardcoding a
    backend; agents without an ``agent.sh`` (e.g. claude_code) return 404.
    """
    from services.cowork_agent.registry.agent_registry import space_agent
    agent = space_agent()
    script = (agent_dir(agent) / "agent.sh").resolve()
    if not script.exists() or not script.is_file():
        raise HTTPException(status_code=404, detail="Gateway script not found")
    # await, not run_sync: a 30 s restart must not stall every other request.
    # output_to_file: the script starts a long-lived gateway, and a pipe would
    # stay open for as long as anything it started holds a copy, so the call
    # would only end at the timeout (whose cleanup then killed the new gateway).
    result = await run([str(script), "restart"], timeout=30, separate_stderr=True, output_to_file=True)
    if result.timed_out:
        return {"status": "error", "error": "Restart timed out after 30s"}
    if result.binary_missing or result.exception is not None:
        raise HTTPException(status_code=500, detail={"error": result.output})
    return {
        "status": "restarted" if result.returncode == 0 else "error",
        "output": result.output,
        "error": result.stderr if result.returncode != 0 else None
    }
