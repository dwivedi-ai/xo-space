"""The SQL on chats, and on how the person arranged them: ``chats``, ``space_settings``,
``intelligence``, ``router_decisions``, ``workspace_requests``.

Plain functions that take the open connection, or a transaction's
``Writes``. Each runs one statement and hands back what SQLite gives; the
caller makes sense of the rows, and owns the transaction and the events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

if TYPE_CHECKING:
    import sqlite3

    from services.cowork_agent.storm.engine.ports import Writes

CHAT_COLUMNS = "id, kind, project_pid, project_name, created_at, settings, retired_at"


def get(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    return conn.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE id = ?", (chat_id,)).fetchone()


def workspace(conn: sqlite3.Connection | Writes) -> tuple | None:
    return conn.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE kind = 'workspace'").fetchone()


def add_workspace(conn: sqlite3.Connection | Writes, chat_id: str, created_at: str) -> None:
    conn.execute("INSERT INTO chats (id, kind, created_at) VALUES (?, 'workspace', ?)", (chat_id, created_at))


def of_project(conn: sqlite3.Connection | Writes, key: str, name: str) -> tuple | None:
    """The chat keyed by ``key``, or the one still keyed by the folder name ``name``."""
    return conn.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE kind = 'project' AND (project_pid = ? "
                        "OR (project_pid = project_name AND project_name = ?))", (key, name)).fetchone()


def add_project(conn: sqlite3.Connection | Writes, chat_id: str, key: str, name: str, created_at: str) -> None:
    conn.execute("INSERT INTO chats (id, kind, project_pid, project_name, created_at) VALUES (?, 'project', ?, ?, ?)",
                 (chat_id, key, name, created_at))


def set_project(conn: sqlite3.Connection | Writes, chat_id: str, key: str, name: str) -> None:
    conn.execute("UPDATE chats SET project_pid = ?, project_name = ? WHERE id = ?", (key, name, chat_id))


def with_key(conn: sqlite3.Connection | Writes, key: str) -> tuple | None:
    return conn.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE project_pid = ?", (key,)).fetchone()


def live_id_of_project(conn: sqlite3.Connection | Writes, name: str, pid: str | None) -> tuple | None:
    """``(id,)`` of the project's live chat, one with its folder name before one with its pid."""
    return conn.execute("SELECT id FROM chats WHERE kind = 'project' AND retired_at IS NULL AND (project_name = ? "
                        "OR (? IS NOT NULL AND project_pid = ?)) ORDER BY project_name = ? DESC LIMIT 1",
                        (name, pid, pid, name)).fetchone()


def retire(conn: sqlite3.Connection | Writes, chat_id: str, retired_at: str, key: str) -> None:
    conn.execute("UPDATE chats SET retired_at = ?, project_pid = ? WHERE id = ?",
                 (retired_at, key, chat_id))


def current(conn: sqlite3.Connection | Writes) -> list[tuple]:
    """Every chat that isn't retired."""
    return conn.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE retired_at IS NULL").fetchall()


# ── what the person set on a conversation (``intelligence``) ─────────────────

def pin(conn: sqlite3.Connection | Writes, scope: str, scope_id: str) -> tuple | None:
    """``(agent, model, effort, permissions, set_by, set_at)``."""
    return conn.execute("SELECT agent, model, effort, permissions, set_by, set_at FROM intelligence "
                        "WHERE scope = ? AND scope_id = ?", (scope, scope_id)).fetchone()


def mark_pin_set(conn: sqlite3.Connection | Writes, scope: str, scope_id: str, set_by: str, set_at: str) -> None:
    conn.execute("INSERT INTO intelligence (scope, scope_id, set_by, set_at) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT (scope, scope_id) DO UPDATE SET set_by = excluded.set_by, set_at = excluded.set_at",
                 (scope, scope_id, set_by, set_at))


def set_pin_column(conn: sqlite3.Connection | Writes, scope: str, scope_id: str, column: str, value: Any) -> None:
    """``column`` goes into the SQL as it is: a name from the code only."""
    conn.execute(f"UPDATE intelligence SET {column} = ? WHERE scope = ? AND scope_id = ?",
                 (value, scope, scope_id))


def delete_empty_thread_pin(conn: sqlite3.Connection | Writes, scope_id: str) -> None:
    conn.execute("DELETE FROM intelligence WHERE scope = 'thread' AND scope_id = ? AND agent IS NULL AND "
                 "model IS NULL AND effort IS NULL AND routing IS NULL AND permissions IS NULL",
                 (scope_id,))


# ── how far the person has seen a chat (``chat_seen``) ───────────────────────

def seen(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    return conn.execute("SELECT seen_at, seen_seq FROM chat_seen WHERE chat_id = ?", (chat_id,)).fetchone()


def set_seen(conn: sqlite3.Connection | Writes, chat_id: str, seen_at: str, seen_seq: int) -> None:
    conn.execute("INSERT INTO chat_seen (chat_id, seen_at, seen_seq) VALUES (?, ?, ?) ON CONFLICT (chat_id) DO "
                 "UPDATE SET seen_at = excluded.seen_at, seen_seq = excluded.seen_seq", (chat_id, seen_at, seen_seq))


def workspace_request_reports_since(conn: sqlite3.Connection | Writes, workspace_chat: str,
                                    since: str) -> sqlite3.Cursor:
    """``(request, project, ts, title, report, at)`` of each report by a thread that serves a request still open,
    oldest first."""
    return conn.execute(
        "SELECT q.id, coalesce(c.project_name, c.project_pid, q.project_chat), t.thread_ts, th.title, r.text, "
        "r.at FROM workspace_requests q JOIN workspace_request_threads l ON l.request_id = q.id "
        "JOIN chats c ON c.id = l.chat_id JOIN tasks t ON t.chat_id = l.chat_id AND t.thread_ts = l.thread_ts "
        "JOIN task_reports r ON r.task_id = t.id JOIN threads th ON th.chat_id = t.chat_id AND th.ts = t.thread_ts "
        "WHERE q.workspace_chat = ? AND q.state IN ('open', 'stopped') AND r.at >= ? ORDER BY r.seq",
        (workspace_chat, since))


def live_projects_by_name(conn: sqlite3.Connection | Writes) -> list[tuple]:
    """``(chat id, name)`` of each project that isn't retired."""
    return conn.execute("SELECT id, coalesce(project_name, project_pid) FROM chats WHERE kind = 'project' AND "
                        "retired_at IS NULL ORDER BY coalesce(project_name, project_pid)").fetchall()


def delete_request_links_of_thread(conn: Writes, chat_id: str, ts: str) -> None:
    conn.execute("DELETE FROM workspace_request_threads WHERE chat_id = ? AND thread_ts = ?", (chat_id, ts))


def delete_router_decisions_on(conn: Writes, chat_id: str, message_id: str) -> None:
    conn.execute("DELETE FROM router_decisions WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))


def delete_intelligence_of_thread(conn: Writes, scope_id: str, session_ids: Sequence[str]) -> None:
    """The choices kept for the thread (``scope_id`` names it) and for its sessions."""
    marks = ", ".join("?" * len(session_ids)) or "NULL"
    conn.execute("DELETE FROM intelligence WHERE (scope = 'thread' AND scope_id = ?) OR (scope = 'session' AND "
                 f"scope_id IN ({marks}))", (scope_id, *session_ids))


def workspace_chat(conn: sqlite3.Connection | Writes) -> tuple | None:
    return conn.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE kind = 'workspace'").fetchone()


def project_chat_by_pid_and_name(conn: sqlite3.Connection | Writes, pid: str, name: str) -> tuple | None:
    return conn.execute(
        f"SELECT {CHAT_COLUMNS} FROM chats WHERE kind = 'project' AND project_pid = ? AND project_name = ?",
        (pid, name)).fetchone()


def project_names_by_pid(conn: sqlite3.Connection | Writes) -> list[tuple]:
    """``(project_pid, project_name)`` of every project chat, retired ones too."""
    return conn.execute(
        "SELECT project_pid, project_name FROM chats WHERE kind = 'project'").fetchall()


def live_project_chats(conn: sqlite3.Connection | Writes) -> list[tuple]:
    return conn.execute(
        f"SELECT {CHAT_COLUMNS} FROM chats WHERE kind = 'project' AND retired_at IS NULL").fetchall()


def project_name_and_pid(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    return conn.execute("SELECT project_name, project_pid FROM chats WHERE id = ?",
                        (chat_id,)).fetchone()


# ── space_settings ───────────────────────────────────────────────────────────

def setting(conn: sqlite3.Connection | Writes, key: str) -> tuple | None:
    """``(value,)``, the value as its JSON text."""
    return conn.execute("SELECT value FROM space_settings WHERE key = ?", (key,)).fetchone()


def settings_with_prefix(conn: sqlite3.Connection | Writes, prefix: str) -> sqlite3.Cursor:
    """``(key, value)`` of every setting whose key starts with ``prefix``."""
    return conn.execute(
        "SELECT key, value FROM space_settings WHERE substr(key, 1, ?) = ?", (len(prefix), prefix))


def save_setting(w: Writes, key: str, value_json: str, now: str) -> None:
    w.execute("INSERT INTO space_settings (key, value, updated_at) VALUES (?, json(?), ?) ON CONFLICT (key) "
              "DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at", (key, value_json, now))


def add_setting_if_missing(w: Writes, key: str, value_json: str, now: str) -> None:
    w.execute("INSERT OR IGNORE INTO space_settings (key, value, updated_at) VALUES (?, json(?), ?)",
              (key, value_json, now))


def setting_scalar(conn: sqlite3.Connection | Writes, key: str) -> tuple | None:
    """``(value,)`` of a setting that is one plain value, as SQLite gives it."""
    return conn.execute("SELECT json_extract(value, '$') FROM space_settings WHERE key = ?",
                        (key,)).fetchone()


# ── intelligence ─────────────────────────────────────────────────────────────

def chat_routing(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    return conn.execute("SELECT routing FROM intelligence WHERE scope = 'chat' AND scope_id = ?", (chat_id,)).fetchone()


def chat_permission_mode(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    return conn.execute("SELECT permissions FROM intelligence WHERE scope = 'chat' AND scope_id = ?",
                        (chat_id,)).fetchone()


def intelligence_pin(conn: sqlite3.Connection | Writes, scope: str, scope_id: str) -> tuple | None:
    """``(agent, model, effort)`` pinned for a scope."""
    return conn.execute(
        "SELECT agent, model, effort FROM intelligence WHERE scope = ? AND scope_id = ?",
        (scope, scope_id)).fetchone()


def add_thread_intelligence(w: Writes, scope_id: str, agent: str | None, model: str | None, effort: str | None,
                            permissions: str | None, set_by: str, now: str) -> None:
    w.execute("INSERT INTO intelligence (scope, scope_id, agent, model, effort, permissions, set_by, "
              "set_at) VALUES ('thread', ?, ?, ?, ?, ?, ?, ?)",
              (scope_id, agent, model, effort, permissions, set_by, now))


# ── router_decisions ─────────────────────────────────────────────────────────

def add_router_decision(w: Writes, decision_id: str, chat_id: str, message_id: str, decided_by: str, route_json: str,
                        now: str) -> None:
    w.execute("INSERT INTO router_decisions (id, chat_id, message_id, decided_by, route, created_at) "
              "VALUES (?, ?, ?, ?, json(?), ?)", (decision_id, chat_id, message_id, decided_by, route_json, now))


def set_router_decision_route(w: Writes, decision_id: str, route_json: str) -> None:
    w.execute("UPDATE router_decisions SET route = json(?) WHERE id = ?",
              (route_json, decision_id))


def pending_router_decisions(conn: sqlite3.Connection | Writes) -> list[tuple]:
    """``(id, chat_id, decided_by, message_id, hops it caused, tagged)`` of each decision not settled, oldest first."""
    return conn.execute(
        "SELECT d.id, d.chat_id, d.decided_by, d.message_id, (SELECT count(*) FROM hops h WHERE h.cause = d.id), "
        "json_extract(d.route, '$.tagged') FROM router_decisions d WHERE json_extract(d.route, '$.pending') "
        "ORDER BY d.created_at").fetchall()


# ── workspace_requests, workspace_request_threads ────────────────────────────

REQUEST_COLUMNS = ("id", "workspace_chat", "project_chat", "message_id", "excerpt", "state", "outcome", "created_at",
                   "updated_at")
_SELECT_REQUEST = f"SELECT {', '.join(REQUEST_COLUMNS)} FROM workspace_requests"


def request(conn: sqlite3.Connection | Writes, request_id: str) -> tuple | None:
    return conn.execute(f"{_SELECT_REQUEST} WHERE id = ?", (request_id,)).fetchone()


def add_request(w: Writes, request_id: str, workspace_chat: str, project_chat: str, message_id: str, excerpt: str,
                now: str) -> None:
    """An open request; one with this id already there is kept as it is."""
    w.execute(f"INSERT INTO workspace_requests ({', '.join(REQUEST_COLUMNS)}) VALUES "
              "(?, ?, ?, ?, ?, 'open', NULL, ?, ?) ON CONFLICT (id) DO NOTHING",
              (request_id, workspace_chat, project_chat, message_id, excerpt, now, now))


def set_request_state(w: Writes, request_id: str, state: str, outcome: str | None, now: str) -> None:
    """``outcome`` None keeps the one it has."""
    w.execute("UPDATE workspace_requests SET state = ?, outcome = coalesce(?, outcome), updated_at = ? WHERE id = ?",
              (state, outcome, now, request_id))


def link_request_thread(w: Writes, request_id: str, chat_id: str, thread_ts: str) -> int:
    """How many rows it added: 0 when the thread was linked already."""
    return w.execute("INSERT INTO workspace_request_threads (request_id, chat_id, thread_ts) VALUES (?, ?, ?) "
                     "ON CONFLICT DO NOTHING", (request_id, chat_id, thread_ts)).rowcount


def request_threads(conn: sqlite3.Connection | Writes, request_id: str) -> sqlite3.Cursor:
    return conn.execute("SELECT chat_id, thread_ts FROM workspace_request_threads WHERE "
                        "request_id = ? ORDER BY rowid", (request_id,))


def requests_of_thread(conn: sqlite3.Connection | Writes, chat_id: str, thread_ts: str,
                       states: Sequence[str]) -> sqlite3.Cursor:
    marks = ", ".join("?" * len(states))
    return conn.execute(
        f"{_SELECT_REQUEST} r WHERE state IN ({marks}) AND EXISTS (SELECT 1 FROM workspace_request_threads l WHERE "
        "l.request_id = r.id AND l.chat_id = ? AND l.thread_ts = ?) ORDER BY created_at, id",
        (*states, chat_id, thread_ts))


def live_requests_of_call(conn: sqlite3.Connection | Writes, session_id: str,
                          message_ids: Sequence[str]) -> sqlite3.Cursor:
    """The live requests whose forward the session's running turn took, or whose copies are among ``message_ids``."""
    cited = (f"OR EXISTS (SELECT 1 FROM hops h, json_each(h.message_ids) j WHERE h.id = r.id AND j.value IN "
             f"({', '.join('?' * len(message_ids))}))") if message_ids else ""
    return conn.execute(
        f"{_SELECT_REQUEST} r WHERE state IN ('open', 'stopped') AND (EXISTS (SELECT 1 FROM wakes k JOIN turns u ON "
        "u.id = k.turn_id WHERE k.id = 'deleg:' || r.id AND u.session_id = ? AND u.status = 'running') "
        f"{cited}) ORDER BY created_at, id", (session_id, *message_ids))


def open_requests_among(conn: sqlite3.Connection | Writes, request_ids: Sequence[str]) -> sqlite3.Cursor:
    return conn.execute(
        f"{_SELECT_REQUEST} WHERE state = 'open' AND id IN ({', '.join('?' * len(request_ids))}) "
        "ORDER BY created_at, id", request_ids)


def request_of_workspace_serving(conn: sqlite3.Connection | Writes, workspace_chat: str, chat_id: str,
                                 thread_ts: str) -> tuple | None:
    """``(1,)`` when the thread serves any request of the workspace chat, open or not."""
    return conn.execute("SELECT 1 FROM workspace_request_threads l JOIN workspace_requests r ON r.id = l.request_id "
                        "WHERE r.workspace_chat = ? AND l.chat_id = ? AND l.thread_ts = ? LIMIT 1",
                        (workspace_chat, chat_id, thread_ts)).fetchone()


def requests_of_workspace(conn: sqlite3.Connection | Writes, workspace_chat: str, since: str,
                          limit: int) -> sqlite3.Cursor:
    """The live ones first, then those changed since ``since``, the latest changed first."""
    return conn.execute(
        f"{_SELECT_REQUEST} WHERE workspace_chat = ? AND (state IN ('open', 'stopped') OR updated_at >= ?) "
        "ORDER BY state NOT IN ('open', 'stopped'), updated_at DESC, id LIMIT ?", (workspace_chat, since, limit))


def thread_permissions(conn: sqlite3.Connection | Writes, scope_id: str) -> tuple | None:
    """``scope_id`` is ``thread_scope(chat, thread)``."""
    return conn.execute(
        "SELECT permissions FROM intelligence WHERE scope = 'thread' AND scope_id = ?",
        (scope_id,)).fetchone()


def project_pid_and_name(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    return conn.execute("SELECT project_pid, project_name FROM chats WHERE id = ?", (chat_id,)).fetchone()


def project_name_by_pid(conn: sqlite3.Connection | Writes, project_pid: str) -> tuple | None:
    return conn.execute("SELECT project_name FROM chats WHERE project_pid = ?", (project_pid,)).fetchone()
