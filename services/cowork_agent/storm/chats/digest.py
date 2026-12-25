"""What a project coordinator no longer hears through wakes, read at the
top of its next real turn (w5-w7-design W5, "Wakes that go away").

A thread's question, result, failure and going quiet wake its coordinator,
each with its own wake; its reports, its other inputs and the items it
opens for the owner don't. ``SinceLastTurn`` is the engine's ``TurnNote``
that gives the coordinator the rest at its next turn, whatever starts it: a
``<since-last-turn>`` block, built from the store, of what happened in its
chat's threads since the chat's coordinator last took a turn (any of its
incarnations, so a successor hears what its predecessor never did): each
task's new latest report, each item a thread opened that is still open,
the owner's own words in a thread, and each runtime its project allows that
``create_task`` now offers or no longer does. Nothing new gives no block. The
bound is to the second, so something at its very edge may be told twice,
never missed; ``read_state`` has the whole picture.

The workspace coordinator runs the whole Space, so each of its turns also
starts with a ``<space>`` brief (``space_brief``): every project, its open
tasks with their thread's state and latest report, what finished or failed
since its last turn, and the items waiting on the owner. It is the state as
of now, read from the store, so it is there even when nothing changed.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.db.repositories import (
    approvals as approvals_db, chat_sessions as chat_sessions_db, chats as chats_db, messages as messages_db,
    threads as threads_db,
)
from services.cowork_agent.storm import runtime_policy
from services.cowork_agent.storm.chats import router as chat_router
from services.cowork_agent.storm.chats.envelope import escape_attr, escape_text
from services.cowork_agent.storm.engine.ports import iso
from services.cowork_agent.storm.notices import RUNTIMES_CHANGED, runtime_line

if TYPE_CHECKING:
    import sqlite3

    from services.cowork_agent.adapters.contract import SessionSpec
    from services.cowork_agent.storm.engine import Engine
    from services.cowork_agent.storm.engine.session import Meta

#: The roles told: a project coordinator is the one whose threads report to it.
TOLD_ROLES = ("project-coordinator", "workspace-coordinator")
#: How many lines a block holds, the latest kept; the rest are counted.
LISTED = 30
INTRO = ("What happened in this project since your last turn, from XO's records. Results, failures and quiet "
         "threads wake you on their own; none of this did. read_state has the whole picture.")
#: The workspace coordinator's: only the work its forwards of the owner's requests started.
WORKSPACE_INTRO = ("What the work on the owner's requests you forwarded did since your last turn, from XO's records. "
                   "Results, failures and quiet threads wake you on their own; none of this did. read_state lists "
                   "your requests.")
SPACE_INTRO = ("The Space as of now, from XO's records: each project's open tasks, what ended since your last turn, "
               "and the owner's open items. Act on it in any project (the thread tools take project); "
               "fetch_project_card and fetch_thread have the detail.")
#: How much the brief names: projects, open tasks a project, and a report's length.
SPACE_PROJECTS = 20
SPACE_TASKS = 8
SPACE_REPORT = 160
OWNER_IN_THREAD = ("The owner's messages in a thread are their own instructions for that thread: never contradict "
                   "them.")


class SinceLastTurn:
    """``ports.TurnNote``: what a coordinator's threads did since its chat's
    coordinator last took a turn. The bound is read from the store, so
    nothing is kept between turns."""

    async def note(self, engine: Engine, meta: Meta, spec: SessionSpec | None, since: str) -> str | None:
        if meta.role not in TOLD_ROLES or not meta.chat_id:
            return None
        lines = await engine.store.read(lambda conn: _lines(conn, meta.chat_id, meta.role, since))
        brief = None
        if meta.role == "workspace-coordinator":
            brief = await engine.store.read(lambda conn: space_brief(conn, meta.chat_id, since))
        if not lines:
            return self._space(engine, brief)
        return "\n".join(filter(None, (self._space(engine, brief), self._since(engine, meta, lines))))

    @staticmethod
    def _space(engine: Engine, brief: list[str] | None) -> str | None:
        if not brief:
            return None
        body = "\n".join(escape_text(line) for line in (SPACE_INTRO, *brief))
        return f'<space current-time="{escape_attr(iso(engine.clock.time()))}">\n{body}\n</space>'

    @staticmethod
    def _since(engine: Engine, meta: Meta, lines: list[tuple[str, str, str]]) -> str:
        kept = lines[-LISTED:]
        earlier = [f"{len(lines) - len(kept)} earlier, in read_state."] if len(lines) > len(kept) else []
        owner = [OWNER_IN_THREAD] if any(kind == "owner" for _at, kind, _text in kept) else []
        intro = WORKSPACE_INTRO if meta.role == "workspace-coordinator" else INTRO
        body = "\n".join(escape_text(line) for line in
                         (intro, *earlier, *(f"- {text}" for _at, _kind, text in kept), *owner))
        return (f'<since-last-turn current-time="{escape_attr(iso(engine.clock.time()))}">\n{body}\n'
                "</since-last-turn>")

    def delivered(self, meta: Meta) -> None:
        """Nothing to move: the next bound is the turn this input starts."""


def _lines(conn: sqlite3.Connection, chat_id: str, role: str, since: str) -> list[tuple[str, str, str]]:
    """``(at, kind, line)`` for each thing since the chat's last coordinator
    turn (``since``, the session's own bound, when there is none), oldest
    first."""
    last = chat_sessions_db.last_turn_start_of_role(conn, chat_id, role)[0]
    bound = last or since
    if role == "workspace-coordinator":
        return _workspace_lines(conn, chat_id, bound)
    found: list[tuple[str, str, str]] = []
    # Every report since then, not only each task's newest: a thread may report several times between turns.
    for ts, title, report, at in threads_db.task_reports_since(conn, chat_id, bound):
        found.append((at, "report", f"Thread {_named(title, ts)} reported at {at}: {report}"))
    for item, ts, title, kind, blocking, asked, at in approvals_db.asked_in_threads_since(conn, chat_id, bound):
        how = f"{kind}, blocking" if blocking else kind
        found.append((at, "item", f"Thread {_named(title, ts)} asked the owner ({how}): {asked}. Review item {item}: "
                                  "add context with annotate_review or tell the owner here; never decide it."))
    for ts, title, text, at in messages_db.owner_words_in_threads_since(conn, chat_id, bound):
        found.append((at, "owner", f"The owner wrote in thread {_named(title, ts)} at {at}: {text}"))
    policy = None
    for at, data in chat_sessions_db.events_of_type_since(conn, RUNTIMES_CHANGED, bound):
        change = json.loads(data)
        if policy is None:
            policy = runtime_policy.effective(chat_router.read_setting(conn, runtime_policy.SPACE_KEY, {}),
                                              chat_router.read_setting(conn, runtime_policy.project_key(chat_id), {}))
        if policy.permits(change["runtime"]) and (line := runtime_line(change["runtime"], change["before"],
                                                                       change["after"], at)):
            found.append((at, "runtime", line))
    return sorted(found, key=lambda entry: entry[0])


def _workspace_lines(conn: sqlite3.Connection, chat_id: str, bound: str) -> list[tuple[str, str, str]]:
    """The reports of the threads that serve the workspace's requests still
    open, each named with its project and request. Outcomes wake it; the
    owner's words in a project and runtime changes are the project's."""
    found: list[tuple[str, str, str]] = []
    for request, project, ts, title, report, at in chats_db.workspace_request_reports_since(conn, chat_id, bound):
        found.append((at, "report", f"Project “{project}”, thread {_named(title, ts)} (request {request}) reported "
                                    f"at {at}: {report}"))
    return found


def _named(title: Any, ts: str) -> str:
    return f"“{title or ts}” ({ts})"


def space_brief(conn: sqlite3.Connection, workspace_chat: str, since: str) -> list[str]:
    """The workspace coordinator's view of the Space: one block of lines per
    live project, then the owner's open items by chat. ``since`` bounds
    "ended": the workspace coordinator's last turn, as for its digest."""
    last = chat_sessions_db.last_turn_start_of_workspace_coordinator(conn, workspace_chat)[0]
    bound = last or since
    projects = chats_db.live_projects_by_name(conn)
    waiting = dict(approvals_db.open_counts_by_chat(conn))
    out: list[str] = []
    for chat_id, name in projects[:SPACE_PROJECTS]:
        open_tasks = threads_db.open_tasks(conn, chat_id)
        ended = threads_db.tasks_ended_since(conn, chat_id, bound)
        items = waiting.get(chat_id, 0)
        head = f"Project “{name}”: {len(open_tasks)} open task{'' if len(open_tasks) == 1 else 's'}"
        head += f", {items} item{'' if items == 1 else 's'} waiting on the owner." if items else "."
        out.append(head)
        for ts, title, report, at, status, active in open_tasks[:SPACE_TASKS]:
            said = f" Latest report ({at}): {_clip(report)}" if report else " No report yet."
            out.append(f"- {_named(title, ts)}: {status or 'no session'}, active {active}.{said}")
        if len(open_tasks) > SPACE_TASKS:
            out.append(f"- {len(open_tasks) - SPACE_TASKS} more open, in fetch_project_card.")
        for ts, title, state in ended:
            out.append(f"- Ended since your last turn: {_named(title, ts)}, {state}.")
    if len(projects) > SPACE_PROJECTS:
        out.append(f"{len(projects) - SPACE_PROJECTS} more projects, in list_projects.")
    if not projects:
        out.append("No projects yet.")
    if mine := waiting.get(workspace_chat, 0):
        out.append(f"This chat: {mine} item{'' if mine == 1 else 's'} waiting on the owner (list_review).")
    return out


def _clip(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= SPACE_REPORT else flat[:SPACE_REPORT - 1] + "…"
