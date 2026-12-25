"""Space's own server: its status, set-up status, stop and restart.

The pages themselves are ``app.routers.ui``'s.
"""

import asyncio
import os
import signal
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from app.middleware.browser_guard import is_local_mutation
from app.core import supervised

router = APIRouter(prefix="/space", tags=["space"])
_SERVER_INSTANCE = str(time.time_ns())


@router.get("/server/status")
async def space_server_status():
    """Lightweight status for the UI (also see /health)."""
    from app.services import ui_build
    from app.services.settings.service import restart_mode

    ui_folder = ui_build.folder()
    return {
        "status": "on",
        "instance_id": _SERVER_INSTANCE,
        "restart_mode": restart_mode(),
        "pid": os.getpid(),
        "space_dir": str(ui_folder),
        "space_dir_exists": ui_folder.exists(),
    }


@router.get("/setup/status")
async def space_setup_status():
    """Workspace metadata and verified account status, without credential values."""
    from app.services.settings.setup_status import snapshot

    return await snapshot()


@router.post("/server/stop")
async def space_server_stop(request: Request):
    """Gracefully stop the server. Local, same-origin only; restart via ./cowork-api.sh start."""
    if not is_local_mutation(request):
        raise HTTPException(status_code=403, detail="stop is allowed from localhost only")

    async def _terminate_soon():
        await asyncio.sleep(0.4)
        os.kill(os.getpid(), signal.SIGTERM)

    if supervised.on():
        try:
            supervised.request_stop()
        except OSError as exc:
            raise HTTPException(status_code=503, detail=f"Could not tell the supervisor to stop: {exc}. "
                                                        "Run xo-space stop instead.")
    asyncio.get_running_loop().create_task(_terminate_soon())
    return {"status": "stopping", "restart": "xo-space start" if supervised.on() else "./cowork-api.sh start"}


@router.post("/server/restart")
async def space_server_restart(request: Request):
    """Restart through the install's supervisor; never start a second server."""
    if not is_local_mutation(request):
        raise HTTPException(status_code=403, detail="restart requires a local, same-origin request")
    from app.services.settings.service import REPO_ROOT, native_restart_pid, restart_mode
    from app.core.commands import spawn_detached

    mode = restart_mode()
    if mode == "foreground":
        raise HTTPException(status_code=409, detail="Ctrl-C and re-run the server from the terminal where you launched it.")
    if mode == "native":
        pid = native_restart_pid()
        if pid is None:
            raise HTTPException(status_code=409, detail="The native runner changed; refresh before restarting.")
        result = spawn_detached(
            ["./cowork-api.sh", "restart-owned", str(pid), str(os.getpid())], cwd=REPO_ROOT,
        )
        if not result.ok:
            raise HTTPException(status_code=503, detail=f"Could not start the restart script: {result.output}")
    else:
        async def _terminate_soon():
            await asyncio.sleep(0.4)
            os.kill(os.getpid(), signal.SIGTERM)

        # Starlette starts background work only after sending the response body.
        return JSONResponse(
            {"ok": True, "restarting": True, "mode": mode, "instance_id": _SERVER_INSTANCE},
            background=BackgroundTask(_terminate_soon),
        )
    return {"ok": True, "restarting": True, "mode": mode, "instance_id": _SERVER_INSTANCE}
