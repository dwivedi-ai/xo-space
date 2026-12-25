"""The tools a session speaks with in its own chat or thread: post, reply, status, react, or nothing to say."""

from __future__ import annotations

from typing import Any

from services.cowork_agent.storm.chats import rows, shared
from services.cowork_agent.storm.comms import args as a
from services.cowork_agent.storm.comms.calls import ToolCall
from services.cowork_agent.storm.comms.scope import _message
from services.cowork_agent.storm.comms.tools import EMOJI_MAX, LONG_TEXT_MAX, WORD_MAX
from services.cowork_agent.storm.engine import Writes


async def post_message(t: ToolCall) -> dict[str, Any]:
    text = a.text(t.args, "text")
    return await t.write(lambda w: {"message_id": rows.add_message(
        w, chat_id=t.caller.chat_id, author_kind="agent", author_id=t.caller.role,
        author_session_id=t.caller.session_id, text=text, extra=shared.extra_for(w, t.caller.session_id))["id"]})


async def reply(t: ToolCall) -> dict[str, Any]:
    text = a.text(t.args, "text")
    caller = t.caller

    def fn(w: Writes) -> dict[str, Any]:
        message = rows.add_message(w, chat_id=caller.chat_id, thread_ts=caller.thread_ts, author_kind="agent",
                                   author_id="thread", author_session_id=caller.session_id, text=text,
                                   extra=shared.extra_for(w, caller.session_id))     # what the turn shared
        return {"message_id": message["id"], "thread_id": caller.thread_ts}
    return await t.write(fn)


async def update_status(t: ToolCall) -> dict[str, Any]:
    text = a.text(t.args, "text", limit=LONG_TEXT_MAX)
    caller = t.caller

    def fn(w: Writes) -> dict[str, Any]:
        rows.update_thread(w, caller.chat_id, caller.thread_ts, status_md=text)
        return {"ok": True, "thread_id": caller.thread_ts}
    return await t.write(fn)


async def react(t: ToolCall) -> dict[str, Any]:
    message_id, emoji = a.text(t.args, "message_id"), a.text(t.args, "emoji", limit=EMOJI_MAX)

    def fn(w: Writes) -> dict[str, Any]:
        rows.add_reaction(w, _message(w, t, message_id), emoji=emoji, by=t.caller.session_id)
        return {"ok": True, "message_id": message_id}
    return await t.write(fn)


async def no_reply_needed(t: ToolCall) -> dict[str, Any]:
    a.text(t.args, "reason", limit=WORD_MAX)
    return await t.write(lambda w: {"ok": True})
