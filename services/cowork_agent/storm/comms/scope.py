"""What a caller may reach: the threads of its chat, and the messages it cites, copied with their true authors."""

from __future__ import annotations

from typing import Any, Mapping

from app.db.repositories import agent_tools as agent_tools_db
from services.cowork_agent.storm.chats import rows
from services.cowork_agent.storm.comms.calls import CitationRefused, CommsError, ToolCall
from services.cowork_agent.storm.engine import Writes


def _in_scope(t: ToolCall, message: Mapping[str, Any] | None) -> bool:
    caller = t.caller
    if message is None or message["chat_id"] != caller.chat_id:
        return False
    if caller.role == "thread":
        return message["thread_ts"] == caller.thread_ts or message["id"] == caller.thread_ts
    return True


def _message(w: Writes, t: ToolCall, message_id: str) -> dict[str, Any]:
    message = rows.get_message(w, message_id)
    if not _in_scope(t, message):
        raise CommsError("no_such_message", f"There is no message {message_id!r} you can reach.")
    return message


def _cited(w: Writes, t: ToolCall, message_ids: list[str]) -> list[dict[str, Any]]:
    """The messages an agent cites, copied from the store (ch 12 §6), each
    with its true author: any message of the caller's scope, the owner's, an
    agent's or XO's. Each cited owner message is preceded by the message it
    answered (``answered``), so an owner's bare "yes" reaches the receiver
    with the proposal it said yes to. An id that isn't there, or is outside
    the caller's scope, is refused: one that isn't there or is another
    chat's with ``CitationRefused``, which also tells the founder (plan W8);
    a real message of this chat outside a thread's own lane plainly."""
    cited = []
    for message_id in message_ids:
        message = rows.get_message(w, message_id)
        if _in_scope(t, message):
            cited.append(message)
        elif message is not None and message["chat_id"] == t.caller.chat_id:
            # A real message of this chat a thread can't reach (the main timeline, another thread): the scope
            # keeps what a thread reads in its own lane, so it's a plain refusal, not a claim of authority.
            raise CommsError("out_of_scope", f"{message_id!r} is outside your thread: a thread cites only its own "
                                             "thread's messages and its root message. Ask your coordinator (ask, to "
                                             "\"coordinator\"), which can cite it.")
        else:
            raise CitationRefused("no_such_message", f"There is no message {message_id!r} you can reach.",
                                  cited=message_id)
    out: list[dict[str, Any]] = []
    seen = {m["id"] for m in cited}
    for message in cited:
        prior = answered(w, message) if message["author_kind"] == "owner" else None
        if prior is not None and prior["id"] not in seen and _in_scope(t, prior):
            seen.add(prior["id"])
            out.append(prior)
        out.append(message)
    return out


def answered(conn, message: Mapping[str, Any]) -> dict[str, Any] | None:
    """The message an owner's message answers: the one it replies to, else
    an agent's message right before it in the same place (the timeline, or
    the same thread), the proposal a short "yes" or "no" is about."""
    if message.get("reply_to"):
        return rows.get_message(conn, message["reply_to"])
    row = agent_tools_db.message_before(conn, rows.MESSAGE_COLUMNS, message["chat_id"], message["thread_ts"],
                                        message["seq"])
    prior = rows.message_view(row) if row else None
    return prior if prior is not None and prior["author_kind"] == "agent" else None


def _owner_cited(cited: list[Mapping[str, Any]], action: str) -> list[Mapping[str, Any]]:
    """The owner's own messages among ``cited``, for what acts in the owner's
    name; none is a plain refusal (an agent's message is a fine citation,
    but it doesn't carry the owner's word)."""
    owners = [m for m in cited if m["author_kind"] == "owner"]
    if not owners:
        raise CommsError("owner_message_needed", f"{action} needs the owner's word: cite at least one of the owner's "
                                                 "own messages in context_message_ids (an agent's message can be "
                                                 "cited beside it, but doesn't carry the owner's authority), or ask "
                                                 "the owner first (ask, to \"founder\").")
    return owners


def _thread(w: Writes, t: ToolCall, thread_id: str | None) -> dict[str, Any]:
    """The thread a call is about: a thread's own, or one of the
    coordinator's chat."""
    caller = t.caller
    if caller.role == "thread":
        if thread_id and thread_id != caller.thread_ts:
            raise CommsError("not_your_thread", "A thread can only act on its own thread.")
        thread_id = caller.thread_ts
    elif not thread_id:
        raise CommsError("missing_argument", "thread_id is required.")
    thread = rows.get_thread(w, caller.chat_id, thread_id)
    if thread is None:
        raise CommsError("no_such_thread", f"There is no thread {thread_id!r} in this chat.")
    if rows.deleted(w, caller.chat_id, thread_id) is not None:
        raise CommsError("thread_deleted", f"The owner deleted thread {thread_id!r}; it takes nothing more.")
    return thread


def founders_own(message: Mapping[str, Any]) -> bool:
    """Whether a stored message is the founder's own words in its chat: the
    owner's, and not a copy forwarded from another chat."""
    return message["author_kind"] == "owner" and not message["extra"].get("forwarded_from")
