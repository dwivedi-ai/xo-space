"""The tools that read: projects, threads, the timeline, messages and search."""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

from app.db.repositories import agent_tools as agent_tools_db, sessions as sessions_db
from services.cowork_agent.storm import chats as chats_pkg
from services.cowork_agent.storm.chats import requests, rows
from services.cowork_agent.storm.comms import args as a
from services.cowork_agent.storm.comms.calls import CommsError, ToolCall
from services.cowork_agent.storm.comms.scope import _message, _thread
from services.cowork_agent.storm.comms.tools import MAX_FETCH_IDS, MAX_SEARCH_WORDS, WORD_MAX
from services.cowork_agent.storm.engine import Writes
from services.cowork_agent.storm.records import results, tasks

FETCH_TIMELINE = 30
#: How many messages a search returns unless asked, and how much of each it shows around its first match.
SEARCH_RESULTS, SEARCH_EXCERPT = 20, 300
FETCH_THREAD = 20
OPEN_THREADS_LISTED = 10
THREADS_LISTED = 20


def _brief(message: Mapping[str, Any]) -> dict[str, Any]:
    out = {"id": message["id"], "author_kind": message["author_kind"], "author_id": message["author_id"],
           "written_at": message["created_at"], "text": message["text"], "thread_ts": message["thread_ts"]}
    if forwarded := message["extra"].get("forwarded_from"):
        out["forwarded_from"] = forwarded
    return out


def _thread_row(w: Writes, thread: Mapping[str, Any]) -> dict[str, Any]:
    card = rows.latest_card(w, thread["chat_id"], thread["ts"]) or {}
    agent = sessions_db.agent_row(w, thread["session_id"])
    task = tasks.of_thread(w, thread["chat_id"], thread["ts"])
    return {"thread_id": thread["ts"], "title": thread["title"], "label": thread["label"],
            "state": thread["activity"], "wait_reason": thread["wait_reason"],
            "waiting_until": thread["waiting_until"], "round": round_view(w, task) if task else None,
            "agent": agent[0] if agent else None, "headline": card.get("headline"),
            "needs_you": card.get("needs_you"), "last_activity_at": thread["updated_at"]}


def round_view(w: Writes, task: tasks.Task) -> dict[str, Any]:
    """A task's current round (its number, task state and start) and the last result that ended a round."""
    rounds = tasks.rounds(w, task)
    ended = next((r for r in reversed(rounds) if r.results), None)
    result_id = ended.results[-1] if ended else None
    summary = next((r.summary for r in results.of_task(w, task.id) if r.id == result_id), None)
    return {"number": rounds[-1].number, "task_state": task.state, "since": rounds[-1].began_at,
            "last_result": {"round": ended.number, "result_id": result_id, "summary": summary} if ended else None}


async def list_projects(t: ToolCall) -> dict[str, Any]:
    names = await asyncio.to_thread(chats_pkg.project_folders)
    described = await asyncio.to_thread(lambda: {n: chats_pkg.describe_project(n) for n in names})

    def fn(w: Writes) -> dict[str, Any]:
        out = []
        for name in names:
            chat = agent_tools_db.project_chat_row(w, name)
            threads = [th for th in rows.list_threads(w, chat[0]) if th["state"] != "resolved"] if chat else []
            out.append({"project": name, "description": described[name],
                        "open_threads": [{"thread_id": th["ts"], "title": th["title"], "state": th["activity"]}
                                         for th in threads[:OPEN_THREADS_LISTED]]})
        return {"projects": out}
    return await t.write(fn)


async def fetch_project_card(t: ToolCall) -> dict[str, Any]:
    name = a.text(t.args, "project")
    if name not in await asyncio.to_thread(chats_pkg.project_folders):
        raise CommsError("no_such_project", f"There is no project {name!r}. Use list_projects.")
    description = await asyncio.to_thread(chats_pkg.describe_project, name)

    def fn(w: Writes) -> dict[str, Any]:
        chat = agent_tools_db.project_chat_row(w, name)
        threads = rows.list_threads(w, chat[0], limit=THREADS_LISTED) if chat else []
        return {"project": name, "description": description, "threads": [_thread_row(w, th) for th in threads]}
    return await t.write(fn)


async def list_thread_sessions(t: ToolCall) -> dict[str, Any]:
    return await t.write(lambda w: {"threads": [_thread_row(w, th) for th in rows.list_threads(w, t.caller.chat_id)]})


async def fetch_thread(t: ToolCall) -> dict[str, Any]:
    thread_id = a.text(t.args, "thread_id", required=False)
    limit = a.limit(t.args, FETCH_THREAD)

    def fn(w: Writes) -> dict[str, Any]:
        thread = _request_thread(w, t, thread_id) if t.caller.role == "workspace-coordinator" else _thread(
            w, t, thread_id)
        task = tasks.of_thread(w, thread["chat_id"], thread["ts"])
        root = rows.get_message(w, thread["ts"])
        recent = rows.latest_messages(w, chat_id=thread["chat_id"], thread_ts=thread["ts"], limit=limit)
        return {"thread_id": thread["ts"], "title": thread["title"], "label": thread["label"],
                "state": thread["activity"], "wait_reason": thread["wait_reason"],
                "waiting_until": thread["waiting_until"], "round": round_view(w, task) if task else None,
                "status": thread["status_md"],
                "card": rows.latest_card(w, thread["chat_id"], thread["ts"]), "root": _brief(root) if root else None,
                "messages": [_brief(m) for m in recent]}
    return await t.write(fn)


def _request_thread(w: Writes, t: ToolCall, thread_id: str | None) -> dict[str, Any]:
    """For the workspace coordinator, a project thread that serves one of
    its requests (read_state lists them); any other is the project's own."""
    if not thread_id:
        raise CommsError("invalid_argument", "Name the thread: thread_id, from read_state's requests.")
    for (chat_id,) in agent_tools_db.request_thread_chats(w, thread_id):
        if requests.serves(w, t.caller.chat_id, chat_id, thread_id):
            thread = rows.get_thread(w, chat_id, thread_id)
            if thread is not None:
                return thread
    raise CommsError("not_your_request", f"Thread {thread_id} serves none of your requests; read_state lists the "
                                         "threads that do. Ask its project with forward_to_project instead.")


async def fetch_timeline(t: ToolCall) -> dict[str, Any]:
    limit = a.limit(t.args, FETCH_TIMELINE)
    return await t.write(lambda w: {"messages": [_brief(m) for m in rows.latest_messages(
        w, chat_id=t.caller.chat_id, thread_ts=None, limit=limit)]})


async def search_messages(t: ToolCall) -> dict[str, Any]:
    """The caller's chat's messages holding every word of ``query``, newest
    first, each cut to an excerpt around its first match (``fetch_messages``
    gives the whole text)."""
    words = list(dict.fromkeys(a.text(t.args, "query", limit=WORD_MAX).lower().split()))
    if len(words) > MAX_SEARCH_WORDS:
        raise CommsError("too_many", f"query may hold at most {MAX_SEARCH_WORDS} words.")
    thread_id = a.text(t.args, "thread_id", required=False)
    limit = a.limit(t.args, SEARCH_RESULTS)

    def fn(w: Writes) -> dict[str, Any]:
        thread = _thread(w, t, thread_id) if thread_id else None
        found = rows.search_messages(w, chat_id=t.caller.chat_id, thread_ts=thread["ts"] if thread else None,
                                     words=words, limit=limit + 1)
        return {"messages": [{**_brief(m), "text": _excerpt(m["text"], words[0])} for m in found[:limit]],
                "has_more": len(found) > limit}
    return await t.write(fn)


def _excerpt(text: str, word: str) -> str:
    """About ``SEARCH_EXCERPT`` characters of ``text`` around ``word``'s first
    place in it, marked with … where cut."""
    if len(text) <= SEARCH_EXCERPT:
        return text
    start = max(0, min(text.lower().find(word) - SEARCH_EXCERPT // 3, len(text) - SEARCH_EXCERPT))
    return ("…" if start else "") + text[start:start + SEARCH_EXCERPT] + \
        ("…" if start + SEARCH_EXCERPT < len(text) else "")


async def fetch_messages(t: ToolCall) -> dict[str, Any]:
    """Exact messages by id, or a page of the timeline or a thread with a
    ``before`` / ``after`` message as the cursor (by seq)."""
    caller = t.caller
    message_ids = a.ids(t.args, "ids", limit=MAX_FETCH_IDS)
    thread_id = a.text(t.args, "thread_id", required=False)
    before = a.text(t.args, "before", required=False)
    after = a.text(t.args, "after", required=False)
    limit = a.limit(t.args, FETCH_TIMELINE)
    if message_ids and (thread_id or before or after):
        raise CommsError("invalid_argument", "Ask for ids, or for a page with thread_id, before or after; not both.")
    if before and after:
        raise CommsError("invalid_argument", "Page with before or with after, not both.")

    def fn(w: Writes) -> dict[str, Any]:
        if message_ids:
            return {"messages": [_brief(_message(w, t, m)) for m in message_ids], "has_more": False}
        thread = _thread(w, t, thread_id) if thread_id or caller.role == "thread" else None
        where = {"chat_id": caller.chat_id, "thread_ts": thread["ts"] if thread else None}
        if after:
            page = rows.page_messages(w, **where, timeline=thread is None, after_seq=_message(w, t, after)["seq"],
                                      limit=limit + 1)
            return {"messages": [_brief(m) for m in page[:limit]], "has_more": len(page) > limit}
        if before:
            page = rows.page_messages(w, **where, timeline=thread is None, before_seq=_message(w, t, before)["seq"],
                                      limit=limit + 1)
        else:
            page = rows.latest_messages(w, **where, limit=limit + 1)
        return {"messages": [_brief(m) for m in page[-limit:]], "has_more": len(page) > limit}
    return await t.write(fn)
