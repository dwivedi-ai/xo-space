"""SQL on scheduled jobs: their runs, results and the threads they started.

Each function runs one statement on the connection it is given: the open
one, or the transaction of the caller (``Tx``, ``Writes``), which executes
the same way. Opening transactions, and what a row means, is the caller's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3


#: A finished try with its tree still there: (chat, ts) of each, or of one when a thread is given.
_TRY_TREES_LEFT = ("SELECT t.chat_id, t.ts FROM threads t JOIN messages m ON m.id = t.ts "
                   "WHERE json_extract(m.extra, '$.try') AND t.worktree_path IS NOT NULL AND t.deleted_at IS NULL "
                   "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.type = 'worktree.removed' "
                   "AND +e.chat_id = t.chat_id AND +e.thread_ts = t.ts)")


def unregistered_items(conn: sqlite3.Connection) -> list[tuple]:
    """The allowed ``create_job`` items whose job isn't registered yet, oldest first: (id,) of each."""
    return conn.execute(
        "SELECT id FROM review_items WHERE kind = 'create_job' AND state = 'decided' "
        "AND json_extract(decision, '$.decision') = 'allow' AND json_extract(decision, '$.job_id') IS NULL "
        "AND json_extract(decision, '$.job_error') IS NULL ORDER BY seq").fetchall()


def settle_item(conn: sqlite3.Connection, item_id: str, key: str, value: str) -> int:
    """Set ``key`` in a review item's decision unless its job is settled already; how many rows changed."""
    return conn.execute("UPDATE review_items SET decision = json_set(decision, ?, ?) WHERE id = ? "
                        "AND json_extract(decision, '$.job_id') IS NULL "
                        "AND json_extract(decision, '$.job_error') IS NULL",
                        (f"$.{key}", value, item_id)).rowcount


def job_of_root_message(conn: sqlite3.Connection, message_id: str, chat_id: str) -> tuple | None:
    """The (job id, fire_at) a run's root message carries; both None on any other message."""
    return conn.execute("SELECT json_extract(extra, '$.job.id'), json_extract(extra, '$.job.fire_at') FROM messages "
                        "WHERE id = ? AND chat_id = ?", (message_id, chat_id)).fetchone()


def fire_events(conn: sqlite3.Connection, job_id: str) -> list[tuple]:
    """A job's ``fire`` and ``result`` events, newest first: (action, data) of each."""
    return conn.execute(
        "SELECT json_extract(data, '$.action'), data FROM events WHERE type = 'timer' AND "
        "json_extract(data, '$.id') = ? AND json_extract(data, '$.action') IN ('fire', 'result') ORDER BY seq DESC",
        (job_id,)).fetchall()


def thread_of_wake(conn: sqlite3.Connection, wake_id: str) -> tuple | None:
    """The (chat_id, thread_ts) of the session a wake went to."""
    return conn.execute("SELECT s.chat_id, s.thread_ts FROM wakes w JOIN sessions s ON s.id = w.session_id "
                        "WHERE w.id = ?", (wake_id,)).fetchone()


def message_by_client_id(conn: sqlite3.Connection, chat_id: str, client_id: str) -> tuple | None:
    """The (chat_id, id) of the chat's message with that client id."""
    return conn.execute("SELECT chat_id, id FROM messages WHERE chat_id = ? AND client_id = ?",
                        (chat_id, client_id)).fetchone()


def latest_run(conn: sqlite3.Connection, first_key: str, after_key: str) -> tuple | None:
    """The latest run whose root message's key is in [first_key, after_key):
    (chat_id, ts, session status, retired, has waiting inputs)."""
    return conn.execute(
        "SELECT t.chat_id, t.ts, s.status, s.retired_at IS NOT NULL, "
        "EXISTS (SELECT 1 FROM wakes k WHERE k.session_id = s.id "
        "AND k.state IN ('queued', 'taken')) FROM sessions s JOIN threads t ON t.chat_id = s.chat_id AND "
        "t.ts = s.thread_ts JOIN messages m ON m.id = t.ts WHERE s.preset = 'job' AND m.client_id >= ? AND "
        "m.client_id < ? ORDER BY m.seq DESC LIMIT 1", (first_key, after_key)).fetchone()


def try_trees_left(conn: sqlite3.Connection, chat_id: str | None, ts: str | None) -> list[tuple]:
    """The tries whose worktree is still there, (chat_id, ts) of each: the thread ``ts`` alone, else all."""
    return conn.execute(_TRY_TREES_LEFT + (" AND t.chat_id = ? AND t.ts = ?" if ts else ""),
                        (chat_id, ts) if ts else ()).fetchall()


def lease_release_reason_row(conn: sqlite3.Connection, resource: str) -> tuple | None:
    """Why the latest ended lease on ``resource`` ended, as a row: (released_why,)."""
    return conn.execute("SELECT released_why FROM leases WHERE resource = ? "
                        "AND released_at IS NOT NULL ORDER BY released_at DESC, rowid DESC "
                        "LIMIT 1", (resource,)).fetchone()


def thread_session_row(conn: sqlite3.Connection, chat_id: str, thread_ts: str) -> tuple | None:
    """A thread's session, as a row: (session_id,)."""
    return conn.execute("SELECT session_id FROM threads WHERE chat_id = ? AND ts = ?",
                        (chat_id, thread_ts)).fetchone()
