"""SQL of the tools agents speak with: what they read of chats, messages, hops and review items.

Each function runs one statement on the connection it is given: the open
one, or the transaction of the caller (``Tx``, ``Writes``), which executes
the same way. Opening transactions, and what a row means, is the caller's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3


def project_names(conn: sqlite3.Connection) -> list[tuple]:
    """Every project chat: (id, project_name)."""
    return conn.execute("SELECT id, project_name FROM chats WHERE kind = 'project'").fetchall()


def project_chat_row(conn: sqlite3.Connection, project_name: str) -> tuple | None:
    """A project's chat, as a row: (id,)."""
    return conn.execute("SELECT id FROM chats WHERE kind = 'project' AND project_name = ?", (project_name,)).fetchone()


def chat_project(conn: sqlite3.Connection, chat_id: str) -> tuple | None:
    """A chat's (project_name, project_pid)."""
    return conn.execute("SELECT project_name, project_pid FROM chats WHERE id = ?", (chat_id,)).fetchone()


def message_before(conn: sqlite3.Connection, columns: str, chat_id: str, thread_ts: str | None,
                   seq: int) -> tuple | None:
    """The message right before ``seq`` in the same place (the timeline, or the same thread)."""
    return conn.execute(f"SELECT {columns} FROM messages WHERE chat_id = ? AND thread_ts IS ? "
                        "AND seq < ? ORDER BY seq DESC LIMIT 1", (chat_id, thread_ts, seq)).fetchone()


def forwarded_copies(conn: sqlite3.Connection, chat_id: str, originals: list[str]) -> sqlite3.Cursor:
    """The timeline's copies of the messages ``originals``, oldest first: (id, original's id) of each."""
    marks = ", ".join("?" * len(originals))
    return conn.execute(
        "SELECT id, json_extract(extra, '$.forwarded_from.message_id') FROM messages WHERE chat_id = ? AND "
        f"thread_ts IS NULL AND json_extract(extra, '$.forwarded_from.message_id') IN ({marks}) ORDER BY seq",
        (chat_id, *originals))


def hop(conn: sqlite3.Connection, columns: str, hop_id: str) -> tuple | None:
    """One hop's ``columns``."""
    return conn.execute(f"SELECT {columns} FROM hops WHERE id = ?", (hop_id,)).fetchone()


def latest_unanswered_hop(conn: sqlite3.Connection, columns: str, chat_id: str, kinds: tuple[str, ...], to_role: str,
                          from_session: str | None, thread_ts: str | None) -> tuple | None:
    """The latest hop of any of ``kinds`` to ``to_role`` not answered yet,
    from one session and on one thread when they are given."""
    marks = ", ".join("?" * len(kinds))
    return conn.execute(f"SELECT {columns} FROM hops WHERE chat_id = ? AND kind IN ({marks}) AND to_role = ? "
                        "AND state <> 'answered' AND (? IS NULL OR from_session = ?) AND (? IS NULL OR thread_ts = ?) "
                        "ORDER BY seq DESC LIMIT 1",
                        (chat_id, *kinds, to_role, from_session, from_session, thread_ts, thread_ts)).fetchone()


def first_brief(conn: sqlite3.Connection, chat_id: str, thread_ts: str) -> tuple | None:
    """The first brief a thread was given: (from_session, note)."""
    return conn.execute("SELECT from_session, note FROM hops WHERE chat_id = ? AND thread_ts = ? AND kind = 'brief' "
                        "ORDER BY seq LIMIT 1", (chat_id, thread_ts)).fetchone()


def unanswered_asks(conn: sqlite3.Connection, session_id: str) -> sqlite3.Cursor:
    """A session's asks to a coordinator not answered yet, oldest first: (id, to_role, created_at) of each."""
    return conn.execute(
        "SELECT id, to_role, created_at FROM hops WHERE from_session = ? AND kind = 'ask' AND state <> 'answered' "
        "ORDER BY seq", (session_id,))


def request_thread_chats(conn: sqlite3.Connection, thread_ts: str) -> list[tuple]:
    """The chats in which the thread serves a workspace request: (chat_id,) of each."""
    return conn.execute("SELECT DISTINCT chat_id FROM workspace_request_threads WHERE thread_ts = ?",
                        (thread_ts,)).fetchall()


def review_item_owner(conn: sqlite3.Connection, review_id: str) -> tuple | None:
    """What says who may touch an item: (state, session_id, chat_id, origin, kind)."""
    return conn.execute("SELECT state, session_id, chat_id, origin, kind FROM review_items WHERE id = ?",
                        (review_id,)).fetchone()


def open_items(conn: sqlite3.Connection, chat_id: str) -> list[tuple]:
    """A chat's open items, most urgent first: (id, thread_ts, kind, risk, title, created_at) of each."""
    return conn.execute("SELECT id, thread_ts, kind, risk, title, created_at FROM review_items WHERE chat_id = ? "
                        "AND state = 'open' ORDER BY urgency, seq", (chat_id,)).fetchall()


def open_items_with_blocking(conn: sqlite3.Connection, chat_id: str) -> sqlite3.Cursor:
    """A chat's open items, most urgent first: (id, thread_ts, kind, risk, blocking, title, created_at) of each."""
    return conn.execute(
        "SELECT id, thread_ts, kind, risk, blocking, title, created_at FROM review_items WHERE chat_id = ? "
        "AND state = 'open' ORDER BY urgency, seq", (chat_id,))


def open_asks_of_session(conn: sqlite3.Connection, session_id: str) -> sqlite3.Cursor:
    """The open items a session raised itself, oldest first: (id, kind, title, blocking, created_at) of each."""
    return conn.execute(
        "SELECT id, kind, title, blocking, created_at FROM review_items WHERE session_id = ? AND origin = 'agent' "
        "AND state = 'open' ORDER BY seq", (session_id,))


def review_item_annotations(conn: sqlite3.Connection, review_id: str) -> tuple | None:
    """An item's (annotations as JSON, chat_id, thread_ts, session_id)."""
    return conn.execute("SELECT annotations, chat_id, thread_ts, session_id FROM review_items WHERE id = ?",
                        (review_id,)).fetchone()


def set_review_item_annotations(conn: sqlite3.Connection, review_id: str, annotations: str) -> None:
    """Replace an item's annotations (JSON text)."""
    conn.execute("UPDATE review_items SET annotations = json(?) WHERE id = ?", (annotations, review_id))


def set_memory_version(conn: sqlite3.Connection, chat_id: str, path: str, version: str, session_id: str,
                       now: str) -> None:
    """Record a memory file's version, and who wrote it when."""
    conn.execute("INSERT INTO memory_versions (chat_id, path, version, updated_by_session, updated_at) "
                 "VALUES (?, ?, ?, ?, ?) ON CONFLICT (chat_id, path) DO UPDATE SET version = excluded.version, "
                 "updated_by_session = excluded.updated_by_session, updated_at = excluded.updated_at",
                 (chat_id, path, version, session_id, now))
