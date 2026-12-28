"""SQL on each thread's copy of the files: the worktree columns of ``threads``, and ``thread_git``.

Each function runs one statement on the connection it is given: the open
one, or the transaction of the caller (``Tx``, ``Writes``), which executes
the same way. Opening transactions, and what a row means, is the caller's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3


#: A listing row: the thread, its session's status, its stored git state, and its chat's end.
_ROW_COLUMNS = ("t.chat_id, t.ts, t.session_id, t.worktree_path, t.branch, t.base_commit, t.resolved_at, s.status, "
                "g.state, g.checked_at, g.pr_checked_at, g.tree_detail, c.retired_at, t.created_at")


def tree_to_start(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """A thread's path, branch and base commit, and whether it never saw the project's worktrees."""
    return conn.execute(
        "SELECT worktree_path, branch, base_commit, worktrees_seen IS NULL FROM threads WHERE chat_id = ? "
        "AND ts = ?", (chat_id, ts)).fetchone()


def tree_path(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """A thread's ``(worktree_path,)``."""
    return conn.execute(
        "SELECT worktree_path FROM threads WHERE chat_id = ? AND ts = ?", (chat_id, ts)).fetchone()


def tree_path_and_deletion(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """A thread's path, and when it was deleted."""
    return conn.execute(
        "SELECT worktree_path, deleted_at FROM threads WHERE chat_id = ? AND ts = ?", (chat_id, ts)).fetchone()


def tree_to_remove(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """A thread's session, path and branch, and when it was deleted."""
    return conn.execute(
        "SELECT session_id, worktree_path, branch, deleted_at FROM threads WHERE chat_id = ? AND ts = ?",
        (chat_id, ts)).fetchone()


def tree_path_and_branch(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """A thread's path and branch."""
    return conn.execute(
        "SELECT worktree_path, branch FROM threads WHERE chat_id = ? AND ts = ?", (chat_id, ts)).fetchone()


def tree_to_restore(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """A thread's path, branch and base commit."""
    return conn.execute(
        "SELECT worktree_path, branch, base_commit FROM threads WHERE chat_id = ? AND ts = ?",
        (chat_id, ts)).fetchone()


def set_tree(conn: sqlite3.Connection, chat_id: str, ts: str, changed: dict[str, str], now: str) -> None:
    """Record a thread's new worktree columns; ``changed`` maps column names (the caller's own) to values."""
    conn.execute(f"UPDATE threads SET {', '.join(f'{k} = ?' for k in changed)}, updated_at = ? "
                 "WHERE chat_id = ? AND ts = ?", (*changed.values(), now, chat_id, ts))


def worktrees_seen(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """The ``(worktrees_seen,)`` JSON of a thread."""
    return conn.execute("SELECT worktrees_seen FROM threads WHERE chat_id = ? AND ts = ?",
                        (chat_id, ts)).fetchone()


def worktrees_seen_by_others(conn: sqlite3.Connection, chat_id: str, ts: str) -> list[tuple]:
    """``(ts, worktrees_seen)`` of the chat's other threads that have a list."""
    return conn.execute(
        "SELECT ts, worktrees_seen FROM threads WHERE chat_id = ? AND ts <> ? AND "
        "worktrees_seen IS NOT NULL", (chat_id, ts)).fetchall()


def set_worktrees_seen(conn: sqlite3.Connection, chat_id: str, ts: str, seen: str) -> None:
    """Store the worktrees a thread has seen, as JSON."""
    conn.execute("UPDATE threads SET worktrees_seen = json(?) WHERE chat_id = ? AND ts = ?",
                 (seen, chat_id, ts))


def threads_in_tree(conn: sqlite3.Connection, ts: str, path_like: str) -> list[tuple]:
    """``(chat_id, ts)`` of the threads ``ts`` whose path matches a LIKE pattern (escape ``\\``)."""
    return conn.execute(
        "SELECT chat_id, ts FROM threads WHERE ts = ? AND deleted_at IS NULL AND worktree_path LIKE ? "
        "ESCAPE '\\'", (ts, path_like)).fetchall()


def trees_resolved_before(conn: sqlite3.Connection, cutoff: str) -> list[tuple]:
    """The threads with a tree that were resolved before ``cutoff``, the earliest first."""
    return conn.execute(
        "SELECT chat_id, ts, session_id, worktree_path, branch FROM threads WHERE resolved_at IS NOT NULL AND "
        "resolved_at < ? AND worktree_path IS NOT NULL ORDER BY resolved_at", (cutoff,)).fetchall()


def tree_resolved_before(conn: sqlite3.Connection, chat_id: str, ts: str, cutoff: str, path: str) -> tuple | None:
    """A thread's session and branch, if it was resolved before ``cutoff`` and its tree is ``path``."""
    return conn.execute(
        "SELECT session_id, branch FROM threads WHERE chat_id = ? AND ts = ? AND resolved_at IS NOT NULL AND "
        "resolved_at < ? AND worktree_path = ?", (chat_id, ts, cutoff, path)).fetchone()


def tree_rows(conn: sqlite3.Connection, chat: str | None, after: tuple[str | None, str | None, str | None],
              limit: int) -> list[tuple]:
    """The listing's rows, the newest thread first, from after ``(created_at, chat_id, ts)``; -1 is no limit."""
    return conn.execute(
        f"SELECT {_ROW_COLUMNS} FROM threads t LEFT JOIN sessions s ON s.id = t.session_id "
        "LEFT JOIN thread_git g ON g.chat_id = t.chat_id AND g.thread_ts = t.ts "
        "LEFT JOIN chats c ON c.id = t.chat_id "
        "WHERE t.worktree_path IS NOT NULL AND t.deleted_at IS NULL AND (:chat IS NULL OR t.chat_id = :chat) "
        "AND (:at IS NULL OR (t.created_at, t.chat_id, t.ts) < (:at, :c, :t)) "
        "ORDER BY t.created_at DESC, t.chat_id DESC, t.ts DESC LIMIT :n",
        {"chat": chat, "at": after[0], "c": after[1], "t": after[2], "n": limit}).fetchall()


def tree_row(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """One thread's listing row."""
    return conn.execute(
        f"SELECT {_ROW_COLUMNS} FROM threads t LEFT JOIN sessions s ON s.id = t.session_id "
        "LEFT JOIN thread_git g ON g.chat_id = t.chat_id AND g.thread_ts = t.ts "
        "LEFT JOIN chats c ON c.id = t.chat_id "
        "WHERE t.chat_id = ? AND t.ts = ? AND t.worktree_path IS NOT NULL", (chat_id, ts)).fetchone()


def tracked_trees(conn: sqlite3.Connection) -> list[tuple]:
    """Every thread with a branch and a tree, with its stored git state."""
    return conn.execute(
        "SELECT t.chat_id, t.ts, t.worktree_path, t.resolved_at, g.state, g.checked_at, t.branch, "
        "t.updated_at "
        "FROM threads t LEFT JOIN thread_git g ON g.chat_id = t.chat_id AND g.thread_ts = t.ts "
        "WHERE t.branch IS NOT NULL AND t.worktree_path IS NOT NULL AND t.deleted_at IS NULL "
        # A removed project's threads have nothing left to read.
        "AND NOT EXISTS (SELECT 1 FROM chats c WHERE c.id = t.chat_id AND c.retired_at IS NOT NULL)").fetchall()


def tree_and_git(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """A thread's path, branch and base commit, with its stored git state, pull request check and tree detail."""
    return conn.execute(
        "SELECT t.worktree_path, t.branch, t.base_commit, g.state, g.pr_checked_at, g.tree_detail FROM threads t "
        "LEFT JOIN thread_git g ON g.chat_id = t.chat_id AND g.thread_ts = t.ts WHERE t.chat_id = ? AND t.ts = ?",
        (chat_id, ts)).fetchone()


def thread_not_purged(conn: sqlite3.Connection, chat_id: str, ts: str) -> bool:
    """Whether the thread is still there and wasn't purged."""
    return conn.execute("SELECT 1 FROM threads WHERE chat_id = ? AND ts = ? AND purged_at IS NULL",
                        (chat_id, ts)).fetchone() is not None


def git_state(conn: sqlite3.Connection, chat_id: str, ts: str) -> tuple | None:
    """The stored ``(state,)`` JSON of a thread's git."""
    return conn.execute("SELECT state FROM thread_git WHERE chat_id = ? AND thread_ts = ?",
                        (chat_id, ts)).fetchone()


def git_states_of_chat(conn: sqlite3.Connection, chat_id: str) -> list[tuple]:
    """``(thread_ts, state)`` of the chat's threads."""
    return conn.execute(
        "SELECT thread_ts, state FROM thread_git WHERE chat_id = ?", (chat_id,)).fetchall()


def git_states_of_thread(conn: sqlite3.Connection, chat_id: str, thread_ts: str | None) -> list[tuple]:
    """``(thread_ts, state)`` of one thread, as a list."""
    return conn.execute(
        "SELECT thread_ts, state FROM thread_git WHERE chat_id = ? AND thread_ts IS ?",
        (chat_id, thread_ts)).fetchall()


def store_git_state(conn: sqlite3.Connection, chat_id: str, ts: str, state: str, now: str,
                    pr_checked_at: str | None, tree_detail: str) -> None:
    """Store a thread's git state and tree detail (JSON); no ``pr_checked_at`` keeps the last one."""
    conn.execute("INSERT INTO thread_git (chat_id, thread_ts, state, checked_at, pr_checked_at, tree_detail) "
                 "VALUES (?, ?, json(?), ?, ?, json(?)) ON CONFLICT (chat_id, thread_ts) DO UPDATE SET "
                 "state = excluded.state, checked_at = excluded.checked_at, "
                 "pr_checked_at = coalesce(excluded.pr_checked_at, thread_git.pr_checked_at), "
                 "tree_detail = excluded.tree_detail",
                 (chat_id, ts, state, now, pr_checked_at, tree_detail))
