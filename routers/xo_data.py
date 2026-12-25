"""``/xo/sessions.json``: the merged session telemetry, served from disk."""

import asyncio
import os

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from services.cowork_agent.visualizer.workspace import views

router = APIRouter(prefix="/xo", tags=["xo-data"])

VIEW_MAX_AGE_S = float(os.getenv("XO_VIEW_MAX_AGE_S", "120"))

# Keyed by view name, which is also the URL's and the file's.
_UNAVAILABLE = {
    "sessions": ("sessions_unavailable", "No session telemetry source is currently available."),
}


async def _serve(name: str):
    try:
        # ``stale_ok``: keep the payload even when it is past the window, so a
        # failed rebuild has something correct to fall back on.
        payload, age = views.read(name, max_age_s=VIEW_MAX_AGE_S, stale_ok=True)
    except Exception as exc:  # unreadable file — fall through to a rebuild
        print(f"⚠️ {name} view unreadable ({exc})")
        payload, age = None, None

    if payload is None or views.is_stale(age, VIEW_MAX_AGE_S):
        try:
            rebuilt = await asyncio.to_thread(views.build, name)
        except Exception as exc:
            print(f"⚠️ {name} view rebuild failed ({exc})")
            rebuilt = None
        if rebuilt is not None:
            payload = rebuilt
        elif payload is not None:
            # Stale beats absent, and beats a 503 even harder: the rebuild
            # failed, but the file on disk is still a valid answer.
            print(f"⚠️ {name} view rebuild produced nothing; serving age={age}")

    if payload is None:
        code, message = _UNAVAILABLE[name]
        raise HTTPException(status_code=503, detail={"code": code, "message": message})
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get("/sessions.json")
async def sessions_json():
    """Session telemetry merged across every runtime that reports it."""
    return await _serve("sessions")
