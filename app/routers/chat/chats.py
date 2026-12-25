"""Routes for workspace and project chats: messages, threads (with delete and restore), hops, events and memory,
and Try once (``POST /api/chat/try``: one read-only run of a saved agent, an unsaved form or an open card)."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Query

from app.schemas.chat.chats import (
    ChatUpdate,
    NewMessage,
    Seen,
    ThreadDelete,
    ThreadUpdate,
    TryBody,
)
from app.routers.shared.read_host import require_read_host
from app.routers.shared.ui_writer import require_ui_writer
from app.routers.chat.errors import storm_error
from app.services.chats import service as chats
from app.services.chats import catchup, views
from app.services.chats.threads import deletion
from app.services.chats.messages import delivery
from app.services.schedules import tries
from app.core.errors import ServiceError

router = APIRouter()

def _service() -> chats.Chats:
    return chats.current()


@router.get("/api/chat/chats")
async def list_chats() -> dict:
    try:
        return {"chats": await views.list_chats(_service())}
    except ServiceError as exc:
        raise storm_error(exc)


@router.post("/api/chat/try")
async def try_once(body: TryBody) -> dict:
    try:
        return await tries.start(_service(), project=body.project, task=body.task,
                                 persona=body.persona.model_dump() if body.persona else None, text=body.text,
                                 review_id=body.review_id)
    except ServiceError as exc:
        raise storm_error(exc)


@router.get("/api/chat/chats/{chat_id}")
async def get_chat(chat_id: str) -> dict:
    try:
        return await views.get_chat(_service(), chat_id)
    except ServiceError as exc:
        raise storm_error(exc)


@router.patch("/api/chat/chats/{chat_id}")
async def update_chat(chat_id: str, body: ChatUpdate) -> dict:
    sent: dict[str, Any] = {k: getattr(body, k) for k in body.model_fields_set}
    if "routing" in sent and body.routing is not None:
        sent["routing"] = body.routing.model_dump()
    try:
        return await views.update_chat(_service(), chat_id, **sent)
    except ServiceError as exc:
        raise storm_error(exc)


@router.get("/api/chat/chats/{chat_id}/messages")
async def list_messages(chat_id: str, thread: Optional[str] = None, after_seq: int = Query(0, ge=0),
                        before_seq: Optional[int] = Query(None, ge=1), limit: int = Query(100, ge=1, le=500)) -> dict:
    try:
        found = await views.messages(_service(), chat_id, thread=thread, after_seq=after_seq, before_seq=before_seq,
                                     limit=limit)
    except ServiceError as exc:
        raise storm_error(exc)
    return {"messages": found, **_cursors(found, limit, before_seq)}


@router.post("/api/chat/chats/{chat_id}/messages")
async def post_message(chat_id: str, body: NewMessage) -> dict:
    try:
        return await delivery.post(_service(), chat_id, text=body.text, thread_ts=body.thread_ts,
                                   client_id=body.client_id, attachment_ids=body.attachments)
    except ServiceError as exc:
        raise storm_error(exc)


@router.get("/api/chat/chats/{chat_id}/threads")
async def list_threads(chat_id: str) -> dict:
    try:
        return {"threads": await views.list_threads(_service(), chat_id)}
    except ServiceError as exc:
        raise storm_error(exc)


@router.get("/api/chat/chats/{chat_id}/threads/{ts}")
async def get_thread(chat_id: str, ts: str) -> dict:
    try:
        return await views.get_thread(_service(), chat_id, ts)
    except ServiceError as exc:
        raise storm_error(exc)


@router.patch("/api/chat/chats/{chat_id}/threads/{ts}")
async def update_thread(chat_id: str, ts: str, body: ThreadUpdate) -> dict:
    sent: dict[str, Any] = {k: getattr(body, k) for k in body.model_fields_set}
    if body.intelligence is not None:
        sent["intelligence"] = body.intelligence.model_dump(exclude_none=True)
    try:
        return await views.update_thread(_service(), chat_id, ts, **sent)
    except ServiceError as exc:
        raise storm_error(exc)


@router.delete("/api/chat/chats/{chat_id}/threads/{ts}", dependencies=[Depends(require_read_host),
                                                                      Depends(require_ui_writer)])
async def delete_thread(chat_id: str, ts: str, body: Optional[ThreadDelete] = None) -> dict:
    body = body or ThreadDelete()
    if not body.keep_branch:
        raise storm_error(chats.ChatRefused("keep_branch_required", "A deleted thread's branch is always kept; send "
                                                                    "keep_branch: true."))
    try:
        return await deletion.delete(_service(), chat_id, ts, confirm=body.confirm)
    except ServiceError as exc:
        raise storm_error(exc)


@router.post("/api/chat/chats/{chat_id}/threads/{ts}/restore", dependencies=[Depends(require_read_host),
                                                                             Depends(require_ui_writer)])
async def restore_thread(chat_id: str, ts: str) -> dict:
    try:
        restored = await deletion.restore(_service(), chat_id, ts)
        return {**await views.get_thread(_service(), chat_id, ts), **restored}
    except ServiceError as exc:
        raise storm_error(exc)


@router.get("/api/chat/chats/{chat_id}/hops")
async def list_hops(chat_id: str, thread: Optional[str] = None, after_seq: int = Query(0, ge=0),
                    before_seq: Optional[int] = Query(None, ge=1), limit: int = Query(100, ge=1, le=500)) -> dict:
    try:
        found = await views.hops(_service(), chat_id, thread=thread, after_seq=after_seq, before_seq=before_seq,
                                 limit=limit)
    except ServiceError as exc:
        raise storm_error(exc)
    return {"hops": found, **_cursors(found, limit, before_seq)}


def _cursors(found: list[dict], limit: int, before_seq: int | None) -> dict:
    """Where the next page starts: forward from the last row, and, for a
    page read backwards (``before_seq``), further back from the first."""
    full = len(found) == limit
    out = {"next_after_seq": found[-1]["seq"] if full else None}
    if before_seq is not None:
        out["next_before_seq"] = found[0]["seq"] if full else None
    return out


@router.get("/api/chat/chats/{chat_id}/memory")
async def list_memory(chat_id: str) -> dict:
    try:
        return {"files": await views.memory_files(_service(), chat_id)}
    except ServiceError as exc:
        raise storm_error(exc)


@router.get("/api/chat/chats/{chat_id}/memory/{path}")
async def read_memory(chat_id: str, path: str) -> dict:
    try:
        return await views.memory_file(_service(), chat_id, path)
    except ServiceError as exc:
        raise storm_error(exc)


@router.put("/api/chat/chats/{chat_id}/seen")
async def mark_seen(chat_id: str, body: Optional[Seen] = None) -> dict:
    try:
        return {"seen": await catchup.set_seen(_service(), chat_id, seen_seq=body.seen_seq if body else None)}
    except ServiceError as exc:
        raise storm_error(exc)
