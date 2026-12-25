"""
Plain chat: ``POST /api/chat/prompt``, ``POST /api/chat/abort``,
``GET /api/chat/active`` and ``GET /api/chat/stream/{stream_id}``
(storm ch 17 §2.1, §3; sedc 09 #6, #7).

  POST /api/chat/prompt   storm: {text, session_id?, agent?, model?, effort?, permission_mode?, comms?, cwd?,
                          delivery?: "add"|"now", confirm_stop_runs?, client_id} → {session_id, turn_id}
  POST /api/chat/abort    storm: {session_id} → {session_id, stopped, turn_id}; today's path: {stream_id}
  GET  /api/chat/active   storm's turns running now, one per session
  GET  /api/chat/stream/{stream_id}   today's path only

A prompt is routed from its raw body (``storm/plain.py``): an agent with a
storm runtime chats on storm, whose events reach the UI on storm's own
streams; any other agent keeps today's chat path exactly, with its body, its
answer and its stream. An agent with neither a runtime nor a chat of its own
is refused (``501 unsupported``, feature ``chat``). Storm's errors are
``{"detail": {"code", "message"}}``; a storm body is ``ForbidExtra``.

Today's path is backend-agnostic. An agent may contribute a ``chat``
capability (``services/cowork_agent/adapters/<name>/chat.py``):
  - ``handle_prompt(...)`` — fully owns the prompt (e.g. openclaw's direct
    prefetch path). When absent, the prompt goes through AgentDispatcher.
  - ``get_sse_generator(stream_id, stream_info)`` — the SSE generator for a
    stream that handler registered.
  - ``resolve_agent_id(body)`` — resolve an agent_id/profile from the prompt
    body (e.g. hermes ``model: "hermes/<profile>"``).
All agents without a custom handler stream through AgentDispatcher via
_dispatcher_sse. No backend is named in this file.
"""

import logging

from typing import Any, Literal, Optional

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ValidationError

from routers.cowork_agent.bff.errors import ForbidExtra
from routers.cowork_agent.bff.fields import EffortId
from routers.cowork_agent.storm.errors import storm_error
from services.cowork_agent.storm import engine as storm_engine
from services.cowork_agent.storm import plain
from services.errors import ServiceError

log = logging.getLogger(__name__)

router = APIRouter()


class PlainPrompt(ForbidExtra):
    text: str = Field(min_length=1, max_length=100_000)
    client_id: str = Field(min_length=1, max_length=200)
    session_id: Optional[str] = Field(None, min_length=1, max_length=200)
    agent: Optional[str] = Field(None, min_length=1, max_length=64)
    model: Optional[str] = Field(None, max_length=200)
    effort: Optional[EffortId] = None
    permission_mode: Optional[Literal["ask", "accept_edits", "plan", "deny_unasked", "auto", "bypass"]] = None
    comms: Optional[bool] = None
    cwd: Optional[str] = Field(None, min_length=1, max_length=4096)
    delivery: Optional[Literal["add", "now"]] = None
    confirm_stop_runs: Optional[int] = Field(None, ge=0)


class AbortSession(ForbidExtra):
    session_id: str = Field(min_length=1, max_length=200)


class _OneTarget(ServiceError):
    def __init__(self) -> None:
        super().__init__("one_target", "Send a JSON object naming what to stop: {session_id} for a storm session, or "
                                       "{stream_id} for an agent without a runtime; not both, not neither.",
                         status=400)


async def _raw_json(request: Request) -> Any:
    """The body as JSON, or None when it isn't (today's path then answers
    it as it always has)."""
    try:
        return await request.json()
    except ValueError:
        return None


def _valid(model: type[BaseModel], body: Any) -> BaseModel:
    """The body as ``model``, or FastAPI's own 422 for it."""
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])} for e in exc.errors(include_url=False)])


@router.post("/api/chat/prompt")
async def chat_prompt(request: Request):
    body = await _raw_json(request)
    try:
        to = await plain.route(body)
        prompt = plain.Prompt(**_valid(PlainPrompt, body).model_dump())
        return await plain.prompt(storm_engine.current(), to, prompt)
    except ServiceError as exc:
        raise storm_error(exc)


@router.post("/api/chat/abort")
async def chat_abort(request: Request):
    body = await _raw_json(request)
    try:
        if not isinstance(body, dict) or "session_id" not in body:
            raise _OneTarget()
        return await plain.abort(storm_engine.current(), _valid(AbortSession, body).session_id)
    except ServiceError as exc:
        raise storm_error(exc)


@router.get("/api/chat/active")
async def chat_active() -> dict:
    try:
        return await plain.active(storm_engine.current())
    except ServiceError as exc:
        raise storm_error(exc)
