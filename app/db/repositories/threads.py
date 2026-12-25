"""The SQL on threads and what they show: ``threads``, ``cards``.

Plain functions that take the open connection, or a transaction's
``Writes``. Each runs one statement and hands back what SQLite gives; the
caller makes sense of the rows, and owns the transaction and the events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

if TYPE_CHECKING:
    import sqlite3

    from services.cowork_agent.storm.engine.ports import Writes

THREAD_COLUMNS = ("chat_id, ts, title, label, resolved_at, session_id, cwd, branch, worktree_path, "
                  "base_commit, status_md, outputs, created_at, updated_at, summary, summary_at")


def get(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    return conn.execute(f"SELECT {THREAD_COLUMNS} FROM threads WHERE chat_id = ? AND ts = ?", (chat_id, ts)).fetchone()


def exists(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    return conn.execute("SELECT 1 FROM threads WHERE chat_id = ? AND ts = ?", (chat_id, ts)).fetchone()


def of_chat(conn: sqlite3.Connection | Writes, chat_id: str, limit: int) -> list[tuple]:
    """The chat's threads that aren't deleted, the latest active first; every one with a ``limit`` of -1."""
    return conn.execute(f"SELECT {THREAD_COLUMNS} FROM threads WHERE chat_id = ? AND deleted_at IS NULL "
                        "ORDER BY updated_at DESC, ts DESC LIMIT ?",
                        (chat_id, limit)).fetchall()


def delete_facts(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    """``(chat's retired_at, thread's deleted_at, session's role)``."""
    return conn.execute("SELECT c.retired_at, t.deleted_at, s.role FROM threads t JOIN chats c ON c.id = t.chat_id "
                        "LEFT JOIN sessions s ON s.id = t.session_id WHERE t.chat_id = ? AND t.ts = ?",
                        (chat_id, ts)).fetchone()


def deleted(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    """``(deleted_at, purged_at)`` of a deleted thread."""
    return conn.execute("SELECT deleted_at, purged_at FROM threads WHERE chat_id = ? AND ts = ? AND deleted_at IS NOT "
                        "NULL", (chat_id, ts)).fetchone()


def add(conn: sqlite3.Connection | Writes, *, chat_id: str, ts: str, title: str, session_id: str, cwd: str,
        created_at: str) -> None:
    conn.execute("INSERT INTO threads (chat_id, ts, title, session_id, cwd, created_at, updated_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)", (chat_id, ts, title, session_id, cwd, created_at, created_at))


def update(conn: sqlite3.Connection | Writes, chat_id: str, ts: str, changed: Mapping[str, Any], at: str) -> None:
    """Set the columns ``changed`` names (``outputs`` is JSON text)."""
    sets = ", ".join(f"{k} = json(?)" if k == "outputs" else f"{k} = ?" for k in changed)
    conn.execute(f"UPDATE threads SET {sets}, updated_at = ? WHERE chat_id = ? AND ts = ?",
                 (*changed.values(), at, chat_id, ts))


def touch(conn: sqlite3.Connection | Writes, chat_id: str, ts: str, at: str) -> None:
    conn.execute("UPDATE threads SET updated_at = ? WHERE chat_id = ? AND ts = ?", (at, chat_id, ts))


def latest_card(conn: sqlite3.Connection | Writes, chat_id: str, ts: str, *, include_seq: bool) -> tuple | None:
    """``(card,)``, or ``(card, seq)`` with ``include_seq``."""
    columns = "card, seq" if include_seq else "card"
    return conn.execute(f"SELECT {columns} FROM cards WHERE chat_id = ? AND thread_ts = ? ORDER BY seq DESC LIMIT 1",
                        (chat_id, ts)).fetchone()


def latest_result(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    """``(id, summary, submitted_by)``."""
    return conn.execute("SELECT r.id, r.summary, r.submitted_by FROM results r JOIN tasks t ON t.id = r.task_id "
                        "WHERE t.chat_id = ? AND t.thread_ts = ? ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1",
                        (chat_id, ts)).fetchone()


def git_states(conn: sqlite3.Connection | Writes, chat_id: str, ts: str | None) -> list[tuple]:
    """``(thread_ts, state)`` of the chat's threads, or of thread ``ts`` alone."""
    return conn.execute(
        "SELECT thread_ts, state FROM thread_git WHERE chat_id = ? AND (? IS NULL OR thread_ts = ?)",
        (chat_id, ts, ts)).fetchall()


def permission_modes(conn: sqlite3.Connection | Writes, chat_id: str, ts: str | None) -> list[tuple]:
    """``(ts, session_id, the session's mode, the thread's own setting)`` of the chat's current thread sessions, or of
    thread ``ts`` alone."""
    return conn.execute(
        "SELECT t.ts, t.session_id, json_extract(s.spec, '$.permissions.mode'), i.permissions FROM threads t "
        "JOIN sessions s ON s.id = t.session_id "
        "LEFT JOIN intelligence i ON i.scope = 'thread' AND i.scope_id = t.chat_id || ':' || t.ts "
        "WHERE t.chat_id = ? AND (? IS NULL OR t.ts = ?) AND s.retired_at IS NULL AND s.role = 'thread' "
        "AND s.preset IN ('thread', 'job') ORDER BY t.ts", (chat_id, ts, ts)).fetchall()


def deleted_threads(conn: sqlite3.Connection | Writes) -> sqlite3.Cursor:
    """``(chat_id, ts)`` of every deleted thread."""
    return conn.execute(
        "SELECT chat_id, ts FROM threads WHERE deleted_at IS NOT NULL")


def threads_waiting_on_pool(conn: sqlite3.Connection | Writes, pool_id: str) -> list[tuple]:
    """The live threads whose session runs on that account and has a queued wake."""
    return conn.execute(
        "SELECT t.chat_id, t.ts, t.title FROM threads t JOIN sessions s ON s.id = t.session_id "
        "WHERE s.pool = ? AND s.retired_at IS NULL AND s.paused IS NULL AND t.resolved_at IS NULL "
        "AND EXISTS (SELECT 1 FROM wakes k WHERE k.session_id = s.id AND k.state = 'queued') ORDER BY t.rowid",
        (pool_id,)).fetchall()


def set_branch(conn: sqlite3.Connection | Writes, chat_id: str, ts: str, *, branch: str, base_commit: str) -> None:
    conn.execute("UPDATE threads SET branch = ?, base_commit = ? WHERE chat_id = ? AND ts = ?",
                 (branch, base_commit, chat_id, ts))


def add_card(conn: sqlite3.Connection | Writes, chat_id: str, thread_ts: str, *, seq: int, card: str,
             now: str) -> None:
    """``card`` is its JSON."""
    conn.execute("INSERT INTO cards (chat_id, thread_ts, seq, card, created_at) VALUES (?, ?, ?, json(?), ?)",
                 (chat_id, thread_ts, seq, card, now))


def last_card(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    """``(card,)``."""
    return conn.execute("SELECT card FROM cards WHERE chat_id = ? AND thread_ts = ? ORDER BY seq DESC LIMIT 1",
                        (chat_id, ts)).fetchone()


def next_armed_timer(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    """``(note, due_at)`` of the thread's timer due first; one that waits on an event comes last."""
    return conn.execute("SELECT note, due_at FROM timers WHERE chat_id = ? AND thread_ts = ? AND state = 'armed' "
                        "ORDER BY due_at IS NULL, due_at, id LIMIT 1", (chat_id, ts)).fetchone()


def unresolved(conn: sqlite3.Connection | Writes) -> list[tuple]:
    """``(chat_id, ts)`` of every unresolved thread."""
    return conn.execute("SELECT chat_id, ts FROM threads WHERE resolved_at IS NULL").fetchall()


def unresolved_in_chat(conn: sqlite3.Connection | Writes, chat_id: str) -> list[tuple]:
    return conn.execute("SELECT chat_id, ts FROM threads WHERE chat_id = ? "
                        "AND resolved_at IS NULL", (chat_id,)).fetchall()


def places_of_session(conn: sqlite3.Connection | Writes, session_id: str) -> list[tuple]:
    """``(chat_id, ts)`` of the threads the session serves."""
    return conn.execute("SELECT chat_id, ts FROM threads WHERE session_id = ?", (session_id,)).fetchall()


def task_reports_since(conn: sqlite3.Connection | Writes, chat_id: str, since: str) -> sqlite3.Cursor:
    """``(ts, title, report, at)`` of each report in the chat's threads, oldest first."""
    return conn.execute(
        "SELECT t.thread_ts, th.title, r.text, r.at FROM task_reports r JOIN tasks t ON t.id = r.task_id "
        "JOIN threads th ON th.chat_id = t.chat_id AND th.ts = t.thread_ts WHERE t.chat_id = ? AND r.at >= ? "
        "ORDER BY r.seq", (chat_id, since))


def open_tasks(conn: sqlite3.Connection | Writes, chat_id: str) -> list[tuple]:
    """``(ts, title, last_report, reported_at, session status, updated_at)`` of each, the latest changed first."""
    return conn.execute(
        "SELECT t.thread_ts, th.title, t.last_report, t.reported_at, s.status, th.updated_at FROM tasks t "
        "JOIN threads th ON th.chat_id = t.chat_id AND th.ts = t.thread_ts LEFT JOIN sessions s ON "
        "s.id = th.session_id WHERE t.chat_id = ? AND t.state = 'open' AND th.deleted_at IS NULL "
        "ORDER BY th.updated_at DESC", (chat_id,)).fetchall()


def tasks_ended_since(conn: sqlite3.Connection | Writes, chat_id: str, since: str) -> list[tuple]:
    """``(ts, title, state)`` of each, oldest first."""
    return conn.execute(
        "SELECT t.thread_ts, th.title, t.state FROM tasks t JOIN threads th ON th.chat_id = t.chat_id AND "
        "th.ts = t.thread_ts WHERE t.chat_id = ? AND t.state != 'open' AND t.updated_at >= ? AND "
        "th.deleted_at IS NULL ORDER BY t.updated_at", (chat_id, since)).fetchall()


def git_state(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    return conn.execute("SELECT state FROM thread_git WHERE chat_id = ? AND thread_ts = ?", (chat_id, ts)).fetchone()


def for_deletion(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    """``(session_id, deleted_at, purged_at, branch)``."""
    return conn.execute("SELECT session_id, deleted_at, purged_at, branch FROM threads WHERE chat_id = ? AND "
                        "ts = ?", (chat_id, ts)).fetchone()


def for_restore(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    """``(session_id, deleted_at, purged_at, worktree_path, branch)``."""
    return conn.execute(
        "SELECT session_id, deleted_at, purged_at, worktree_path, branch FROM threads WHERE chat_id = ? AND "
        "ts = ?", (chat_id, ts)).fetchone()


def for_purge(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> tuple | None:
    """``(deleted_at, purged_at, worktree_path)``."""
    return conn.execute("SELECT deleted_at, purged_at, worktree_path FROM threads WHERE chat_id = ? AND "
                        "ts = ?", (chat_id, ts)).fetchone()


def due_for_purge(conn: sqlite3.Connection | Writes, deleted_before: str) -> list[tuple]:
    """``(chat_id, ts)`` of each deleted thread not purged yet, the first deleted first."""
    return conn.execute(
        "SELECT chat_id, ts FROM threads WHERE deleted_at IS NOT NULL AND purged_at IS NULL AND deleted_at < ? "
        "ORDER BY deleted_at", (deleted_before,)).fetchall()


def mark_deleted(conn: sqlite3.Connection | Writes, chat_id: str, ts: str, at: str) -> None:
    conn.execute("UPDATE threads SET deleted_at = ? WHERE chat_id = ? AND ts = ?", (at, chat_id, ts))


def unmark_deleted(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> None:
    conn.execute("UPDATE threads SET deleted_at = NULL WHERE chat_id = ? AND ts = ?", (chat_id, ts))


def delete_cards_and_made(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> None:
    for table in ("cards", "made"):
        conn.execute(f"DELETE FROM {table} WHERE chat_id = ? AND thread_ts = ?", (chat_id, ts))


def delete_git_state(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> None:
    conn.execute("DELETE FROM thread_git WHERE chat_id = ? AND thread_ts = ?", (chat_id, ts))


def clear_purged(conn: sqlite3.Connection | Writes, chat_id: str, ts: str, at: str) -> None:
    """Empty a deleted thread's row and mark it purged; the row stays as its tombstone."""
    conn.execute("UPDATE threads SET title = NULL, label = NULL, status_md = NULL, outputs = '[]', "
                 "worktrees_seen = NULL, summary = NULL, summary_at = NULL, purged_at = ? WHERE chat_id = ? AND ts = ?",
                 (at, chat_id, ts))
