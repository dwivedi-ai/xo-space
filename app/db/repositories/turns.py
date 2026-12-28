"""SQL on turns and events: ``turns`` and ``events``.

Each function runs one statement on the connection it is given: the open
one, or the transaction of the caller (``Tx``, ``Writes``), which executes
the same way. Opening transactions, and what a row means, is the caller's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3


def latest_running_id_row(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """The session's latest running turn, as a row: (id,)."""
    return conn.execute("SELECT id FROM turns WHERE session_id = ? AND status = 'running' ORDER BY started_at DESC "
                        "LIMIT 1", (session_id,)).fetchone()


def latest_running_row(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """The session's latest running turn: (id, origin, started_at)."""
    return conn.execute("SELECT id, origin, started_at FROM turns WHERE session_id = ? AND status = 'running' "
                        "ORDER BY started_at DESC LIMIT 1", (session_id,)).fetchone()


def session_cost(conn: sqlite3.Connection, session_id: str) -> float | None:
    """What a session's turns cost together; None when no cost is known."""
    return conn.execute("SELECT sum(cost_usd) FROM turns WHERE session_id = ?", (session_id,)).fetchone()[0]


def interrupted_in_turn(conn: sqlite3.Connection, session_id: str, turn_id: str, event_type: str) -> bool:
    """Whether an ``interrupt`` event of ``event_type`` is recorded on the turn."""
    return conn.execute("SELECT 1 FROM events WHERE session_id = ? AND turn_id = ? AND type = ? "
                        "AND json_extract(data, '$.action') = 'interrupt' LIMIT 1",
                        (session_id, turn_id, event_type)).fetchone() is not None


def running_turns(conn: sqlite3.Connection, session_id: str) -> list[tuple]:
    """``(id,)`` of a session's running turns."""
    return conn.execute("SELECT id FROM turns WHERE session_id = ? AND status = 'running'",
                        (session_id,)).fetchall()


def interrupt_store_failed(conn: sqlite3.Connection, turn_id: str, now: str) -> None:
    """End a turn whose store write failed."""
    conn.execute("UPDATE turns SET status = 'interrupted', ended_at = ?, stop_reason = 'store_failed' "
                 "WHERE id = ?", (now, turn_id))


def last_turn_start(conn: sqlite3.Connection, session_id: str) -> str | None:
    """When a session's last turn started; before its first, when the session was created."""
    return conn.execute(
        "SELECT COALESCE((SELECT MAX(started_at) FROM turns WHERE session_id = ?), "
        "(SELECT created_at FROM sessions WHERE id = ?))", (session_id, session_id)).fetchone()[0]


def last_queued_event(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """``(data,)`` of a session's last ``queued`` ``session`` event that isn't its retirement."""
    return conn.execute(
        "SELECT data FROM events WHERE session_id = ? AND type = 'session' "
        "AND json_extract(data, '$.status') = 'queued' AND coalesce(json_extract(data, '$.reason'), '') "
        "<> 'retired' ORDER BY seq DESC LIMIT 1", (session_id,)).fetchone()


def session_has_turn(conn: sqlite3.Connection, session_id: str) -> bool:
    """Whether the session ever had a turn."""
    return conn.execute("SELECT 1 FROM turns WHERE session_id = ? LIMIT 1", (session_id,)).fetchone() is not None


def turn_started_at(conn: sqlite3.Connection, turn_id: str) -> tuple | None:
    """A turn's ``(started_at,)``."""
    return conn.execute(
        "SELECT started_at FROM turns WHERE id = ?", (turn_id,)).fetchone()


def running_turns_with_spec(conn: sqlite3.Connection, turn_id: str | None) -> list[tuple]:
    """The running turns (or just ``turn_id``, if it runs) with their session's chat, thread and spec."""
    sql = ("SELECT t.id, t.session_id, s.chat_id, s.thread_ts, s.spec, t.started_at FROM turns t "
           "JOIN sessions s ON s.id = t.session_id WHERE t.status = 'running'")
    return conn.execute(sql + (" AND t.id = ?" if turn_id else ""),
                        (turn_id,) if turn_id else ()).fetchall()


def tool_steps_of_turn(conn: sqlite3.Connection, turn_id: str | None) -> list[tuple]:
    """The turn's tool steps in order: type, call id, kind, target, status and size."""
    return conn.execute(
        "SELECT type, json_extract(data, '$.call_id'), json_extract(data, '$.kind'), "
        "json_extract(data, '$.target'), json_extract(data, '$.status'), json_extract(data, '$.size') "
        "FROM events WHERE turn_id = ? AND type IN ('step.tool', 'step.tool_done') ORDER BY seq",
        (turn_id,)).fetchall()


def reply_since_turn_start(conn: sqlite3.Connection, turn_id: str | None, chat_id: str | None,
                           thread_ts: str | None, session_id: str | None) -> tuple | None:
    """The ``(id,)`` of the session's last message in the thread since the turn started."""
    return conn.execute(
        "SELECT m.id FROM messages m JOIN turns t ON t.id = ? WHERE m.chat_id = ? AND m.thread_ts IS ? "
        "AND m.author_kind = 'agent' AND m.author_session_id = ? AND m.created_at >= t.started_at "
        "ORDER BY m.seq DESC LIMIT 1",
        (turn_id, chat_id, thread_ts, session_id)).fetchone()


def last_worktree_kept_reason(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """The ``(reason,)`` the thread last gave for keeping its worktree."""
    return conn.execute("SELECT json_extract(data, '$.reason') FROM events WHERE chat_id = ? AND thread_ts = ? "
                        "AND type = 'worktree.kept' ORDER BY seq DESC LIMIT 1", (chat_id, ts)).fetchone()


def worktrees_reported(conn: sqlite3.Connection, chat: str | None) -> list[tuple]:
    """The worktrees CLIs made on their own, in one chat or all, the latest first: seq, chat, thread, path, time."""
    return conn.execute(
        "SELECT seq, chat_id, thread_ts, json_extract(data, '$.path'), ts FROM events WHERE "
        "type = 'worktree.reported' AND (:chat IS NULL OR chat_id = :chat) ORDER BY seq DESC",
        {"chat": chat}
    ).fetchall()


def worktrees_removed(conn: sqlite3.Connection, chat: str | None, ts: str | None) -> sqlite3.Cursor:
    """``(chat_id, thread_ts, when, by)`` of each thread's last worktree removal: one pass over that event
    type's index (``+`` keeps SQLite off the chat index, which would walk every event of the chat)."""
    return conn.execute(
        "SELECT chat_id, thread_ts, max(ts), json_extract(data, '$.by') FROM events WHERE type = 'worktree.removed' "
        "AND (:chat IS NULL OR +chat_id = :chat) AND (:ts IS NULL OR +thread_ts = :ts) GROUP BY chat_id, thread_ts",
        {"chat": chat, "ts": ts})


def start(conn: sqlite3.Connection, *, turn_id: str, session_id: str, epoch: int, origin: str, now: str) -> bool:
    """Store a turn that runs now unless one with its id exists; whether it was inserted."""
    return conn.execute(
        "INSERT INTO turns (id, session_id, epoch, origin, status, started_at) VALUES (?, ?, ?, ?, 'running', ?) "
        "ON CONFLICT (id) DO NOTHING", (turn_id, session_id, epoch, origin, now)).rowcount == 1


def session_of(conn: sqlite3.Connection, turn_id: str) -> tuple | None:
    """The turn's session id, as a one-column row."""
    return conn.execute("SELECT session_id FROM turns WHERE id = ?", (turn_id,)).fetchone()


def status(conn: sqlite3.Connection, turn_id: str) -> tuple | None:
    """The turn's status, as a one-column row."""
    return conn.execute("SELECT status FROM turns WHERE id = ?", (turn_id,)).fetchone()


def finish(conn: sqlite3.Connection, turn_id: str, *, status: str, ended_at: str, stop_reason: str | None,
           error_class: str | None, usage: str | None, cost_usd: float | None, cost_source: str | None, wall_ms: int,
           wait_person_ms: int, steps: int, tool_calls: int, peak_rss_kb: int | None, rate_limit: str | None) -> None:
    """How the turn ended, and its numbers; ``usage`` and ``rate_limit`` are JSON text."""
    conn.execute("UPDATE turns SET status = ?, ended_at = ?, stop_reason = ?, error_class = ?, usage = json(?), "
                 "cost_usd = ?, cost_source = ?, wall_ms = ?, wait_person_ms = ?, steps = ?, tool_calls = ?, "
                 "peak_rss_kb = ?, rate_limit = json(?) WHERE id = ?",
                 (status, ended_at, stop_reason, error_class, usage, cost_usd, cost_source, wall_ms, wait_person_ms,
                  steps, tool_calls, peak_rss_kb, rate_limit, turn_id))


def interrupt_by_restart(conn: sqlite3.Connection, turn_id: str, *, ended_at: str, usage: str | None) -> None:
    """The turn was cut short by a restart; a None ``usage`` (JSON text) keeps the stored one."""
    conn.execute("UPDATE turns SET status = 'interrupted', ended_at = ?, stop_reason = 'restart', "
                 "usage = coalesce(json(?), usage) WHERE id = ?", (ended_at, usage, turn_id))


def running(conn: sqlite3.Connection) -> list[tuple]:
    """Every running turn, oldest first: (id, session_id, epoch)."""
    return conn.execute(
        "SELECT id, session_id, epoch FROM turns WHERE status = 'running' ORDER BY started_at").fetchall()


def running_in_conversation(conn: sqlite3.Connection, chat_id: str, thread_ts: str | None) -> list[tuple]:
    """``(turn, session, epoch)`` of what runs on a chat's timeline or in one of its threads."""
    return conn.execute("SELECT t.id, t.session_id, t.epoch FROM sessions s JOIN turns t ON t.session_id = s.id "
                        "WHERE s.chat_id = ? AND s.thread_ts IS ? AND t.status = 'running'",
                        (chat_id, thread_ts)).fetchall()


def running_with_agent(conn: sqlite3.Connection) -> list[tuple]:
    """Every running turn and its session's agent: (id, agent)."""
    return conn.execute(
        "SELECT t.id, s.agent FROM turns t JOIN sessions s ON s.id = t.session_id WHERE t.status = 'running'"
    ).fetchall()


def token_totals(conn: sqlite3.Connection, session_id: str) -> tuple:
    """The session's tokens over every turn: (input, output, cache_write, cache_read)."""
    return conn.execute(
        "SELECT coalesce(sum(json_extract(usage, '$.input')), 0), coalesce(sum(json_extract(usage, '$.output')), 0),"
        " coalesce(sum(json_extract(usage, '$.cache_write')), 0), coalesce(sum(json_extract(usage, '$.cache_read')), 0)"
        " FROM turns WHERE session_id = ?", (session_id,)).fetchone()


def last_native_input(conn: sqlite3.Connection, session_id: str, native_id: str) -> tuple | None:
    """What the session's events last said of input to its CLI session ``native_id``, as a one-column row."""
    return conn.execute(
        "SELECT json_extract(data, '$.native_input') FROM events WHERE session_id = ? "
        "AND type IN ('session', 'native.input') "
        "AND json_extract(data, '$.native_id') = ? AND (json_extract(data, '$.native_input') IS NOT NULL "
        "OR json_extract(data, '$.reason') = 'attached') "
        "ORDER BY seq DESC LIMIT 1", (session_id, native_id)).fetchone()


def last_tool_step(conn: sqlite3.Connection, turn_id: str) -> tuple | None:
    """The data (JSON text) of the turn's last tool step, as a one-column row."""
    return conn.execute("SELECT data FROM events WHERE turn_id = ? AND type = 'step.tool' "
                        "ORDER BY seq DESC LIMIT 1", (turn_id,)).fetchone()
