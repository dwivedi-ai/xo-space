"""``POST /app/restart`` and ``POST /app/update``: this server's own process and checkout, through their scripts."""

from __future__ import annotations

import datetime

from fastapi import APIRouter, HTTPException

from app.core.paths import PROCESS_SCRIPT, UPDATE_SCRIPT
from utils.commands import spawn_detached

router = APIRouter()


@router.post("/app/restart")
async def app_restart():
    """Restart the XO Space API app process via cowork-api.sh."""
    # Timestamped marker: a restart kills every in-flight subprocess (e.g. a
    # pending auth login); correlate this line with mid-flow failures.
    print(f"[app] restart requested at {datetime.datetime.now().isoformat()}, killing process tree")
    script = PROCESS_SCRIPT.resolve()
    if not script.exists() or not script.is_file():
        raise HTTPException(status_code=404, detail="App restart script not found")
    spawned = spawn_detached([str(script), "restart"], cwd=str(script.parent))
    if not spawned.ok:
        raise HTTPException(status_code=500, detail={"error": spawned.output})
    return {
        "status": "accepted",
        "message": "Restart triggered in background"
    }


@router.post("/app/update")
async def app_update():
    """Pull latest code safely via cowork-update.sh in background."""
    script = UPDATE_SCRIPT.resolve()
    if not script.exists() or not script.is_file():
        raise HTTPException(status_code=404, detail="App update script not found")
    spawned = spawn_detached([str(script)], cwd=str(script.parent))
    if not spawned.ok:
        raise HTTPException(status_code=500, detail={"error": spawned.output})
    return {
        "status": "accepted",
        "message": "Update triggered in background"
    }
