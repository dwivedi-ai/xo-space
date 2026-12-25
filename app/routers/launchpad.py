"""Deploying a project to XO Launchpad: the Deploy panel's routes.

  GET    /api/deploy/flow                    flow.json: states, steps, failures, decisions
  GET    /api/deploy/sizes                   ?template=: the machine sizes
  GET    /api/deploy/{project}/check         the state and the filled-in form (files only)
  GET    /api/deploy/{project}/preflight     what a deploy would meet on GitHub and Launchpad
  POST   /api/deploy/{project}               deploy; server-sent events (attaches to a running one)
  DELETE /api/deploy/{project}               stop the running deploy
  GET    /api/deploy/{project}/watch         server-sent events: the running deploy, else the live state;
                                             ?run=&after= or Last-Event-ID resume a run (204: it has ended)
  GET    /api/deploy/{project}/apps          Launchpad apps to link, best matches first
  POST   /api/deploy/{project}/link          {app}: link an existing app
  DELETE /api/deploy/{project}/link          ?forget=: unlink (the app keeps running)
  POST   /api/deploy/{project}/agent         {note?, client_id?}: an agent prepares the project

Thin handlers over ``app/services/launchpad`` (``runs``, ``agent``); the contract
is ``app/services/launchpad/API.md``. Errors answer ``{"detail": {"code",
"message", "fix"?, "data"?}}``.

A deploy acts with the owner's Launchpad and GitHub access, and an agent
never deploys: every write needs the UI writer key, which only the coworker
UI's proxy sends. Every route checks the Host it was sent to.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, AsyncIterator, Iterator, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.schemas.launchpad import (
    APP_NAME,
    AgentRequest,
    DeployRequest,
    LinkRequest,
)
from app.routers.shared.read_host import require_read_host
from app.routers.shared.ui_writer import require_ui_writer
from app.core.errors import ServiceError
from app.services.launchpad import agent, launchpad, runs

router = APIRouter(dependencies=[Depends(require_read_host)])
UI_ONLY = [Depends(require_ui_writer)]

def _error(exc: ServiceError) -> HTTPException:
    """``{code, message, action}`` plus ``fix`` and ``data`` when there are:
    API.md promises every error outside a stream an ``action`` (``manual``
    for a code flow.json doesn't list, such as ``project_not_found``)."""
    detail: dict[str, Any] = {"code": exc.code, "message": exc.message}
    for extra in ("fix", "action", "data"):
        if getattr(exc, extra, None):
            detail[extra] = getattr(exc, extra)
    detail.setdefault("action", launchpad.action(exc.code))
    return HTTPException(status_code=exc.status, detail=detail)


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except ServiceError as exc:
        raise _error(exc) from exc


def _require_json(request: Request) -> None:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail={"code": "json_required",
                                                     "message": "Send an application/json request."})


def _events(source: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(source, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                      "Connection": "keep-alive"})


@router.get("/api/deploy/flow")
async def deploy_flow() -> dict:
    return launchpad.flow()


@router.get("/api/deploy/sizes")
async def deploy_sizes(template: str = Query("github", pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")) -> dict:
    return launchpad.launchpad_sizes(template)


@router.get("/api/deploy/{project}/check")
async def deploy_check(project: str) -> dict:
    with _errors():
        return await runs.check(project)


@router.get("/api/deploy/{project}/preflight")
async def deploy_preflight(project: str, name: Optional[str] = Query(None, pattern=APP_NAME)) -> dict:
    with _errors():
        return await runs.preflight(project, name)


@router.post("/api/deploy/{project}", dependencies=UI_ONLY)
async def deploy(project: str, request: Request, body: Optional[DeployRequest] = None) -> StreamingResponse:
    _require_json(request)
    body = body or DeployRequest()
    with _errors():
        run, attached = await runs.start_deploy(project, body.model_dump(exclude={"env"}), dict(body.env))
    return _events(runs.stream(run, attached))


@router.delete("/api/deploy/{project}", dependencies=UI_ONLY)
async def deploy_stop(project: str) -> dict:
    with _errors():
        return await runs.stop_deploy(project)


@router.get("/api/deploy/{project}/watch", response_model=None)
async def deploy_watch(project: str, run: Optional[str] = Query(None, max_length=64),
                       after: Optional[int] = Query(None, ge=0),
                       last_event_id: Optional[str] = Header(None, max_length=100)) -> StreamingResponse | Response:
    with _errors():
        found = await runs.start_watch(project, runs.parse_resume(last_event_id, run, after))
    if found is None:
        return Response(status_code=204)
    watched, attached, since = found
    return _events(runs.stream(watched, attached, since))


@router.get("/api/deploy/{project}/apps")
async def deploy_apps(project: str) -> dict:
    with _errors():
        return await runs.apps(project)


@router.post("/api/deploy/{project}/link", dependencies=UI_ONLY)
async def deploy_link(project: str, body: LinkRequest, request: Request) -> dict:
    _require_json(request)
    with _errors():
        return await runs.link(project, body.app)


@router.delete("/api/deploy/{project}/link", dependencies=UI_ONLY)
async def deploy_unlink(project: str, forget: bool = False) -> dict:
    with _errors():
        return await runs.unlink(project, forget)


@router.post("/api/deploy/{project}/agent", dependencies=UI_ONLY)
async def deploy_agent(project: str, request: Request, body: Optional[AgentRequest] = None) -> dict:
    _require_json(request)
    body = body or AgentRequest()
    with _errors():
        return await agent.ask_agent(project, note=body.note, client_id=body.client_id)
