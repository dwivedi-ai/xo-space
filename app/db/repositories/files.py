"""SQL on the files that threads made or changed: ``made``.

Each function runs one statement on the connection it is given: the open
one, or the transaction of the caller (``Tx``, ``Writes``), which executes
the same way. Opening transactions, and what a row means, is the caller's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3


#: The sources a person's list shows: what a thread handed over on purpose.
LISTED_SOURCES = ("share", "result", "deploy")
_COLUMNS = ("id, seq, chat_id, thread_ts, message_id, turn_id, kind, source, path, url, name, title, mime, bytes, "
            "copy_path, created_at, updated_at, pinned_at, gone_at")
#: A ``made`` row (``m``) not of a deleted thread (``chats/deletion.py``):
#: hidden from the person's list until the purge removes it.
_SHOWN = ("NOT EXISTS (SELECT 1 FROM threads d WHERE d.chat_id = m.chat_id AND d.ts = m.thread_ts "
          "AND d.deleted_at IS NOT NULL)")


def made_rows(conn: sqlite3.Connection, ids: list[str]) -> list[tuple]:
    """The items with these ids (at least one), the latest changed first."""
    marks = ", ".join("?" * len(ids))
    return conn.execute(f"SELECT {_COLUMNS} FROM made WHERE id IN ({marks}) ORDER BY updated_at DESC, seq DESC",
                        ids).fetchall()


def list_made(conn: sqlite3.Connection, chat_id: str, *, thread: str | None, since: str | None, before: str | None,
              pinned: int | None, limit: int, gone_before: str) -> list[tuple]:
    """The chat's listed or pinned items, the latest changed first, without files gone before ``gone_before``."""
    return conn.execute(
        f"SELECT {_COLUMNS} FROM made m WHERE chat_id = :chat AND (:thread IS NULL OR thread_ts = :thread) "
        f"AND {_SHOWN} AND (pinned_at IS NOT NULL OR (source IN {LISTED_SOURCES} "
        "AND (gone_at IS NULL OR gone_at >= :gone_before))) AND (:since IS NULL OR updated_at >= :since) "
        "AND (:before IS NULL OR updated_at < :before) "
        "AND (:pinned IS NULL OR (pinned_at IS NOT NULL) = :pinned) "
        "ORDER BY updated_at DESC, seq DESC LIMIT :limit",
        {"chat": chat_id, "thread": thread, "since": since, "before": before, "pinned": pinned, "limit": limit,
         "gone_before": gone_before}).fetchall()


def made_source(conn: sqlite3.Connection, made_id: str) -> tuple | None:
    """An item's ``(source,)``."""
    return conn.execute("SELECT source FROM made WHERE id = ?", (made_id,)).fetchone()


def made_before(conn: sqlite3.Connection, made_id: str) -> tuple | None:
    """What an item says before it is recorded again: source, message, turn, bytes, mime and title."""
    return conn.execute("SELECT source, message_id, turn_id, bytes, mime, title FROM made WHERE id = ?",
                        (made_id,)).fetchone()


def made_thread(conn: sqlite3.Connection, made_id: str, chat_id: str) -> tuple | None:
    """The ``(thread_ts,)`` of the chat's item."""
    return conn.execute("SELECT thread_ts FROM made WHERE id = ? AND chat_id = ?", (made_id, chat_id)).fetchone()


def made_pinned(conn: sqlite3.Connection, made_id: str, chat_id: str) -> tuple | None:
    """The ``(pinned_at,)`` of the chat's item."""
    return conn.execute("SELECT pinned_at FROM made WHERE id = ? AND chat_id = ?", (made_id, chat_id)).fetchone()


def made_of_turn_without_message(conn: sqlite3.Connection, turn_id: str | None) -> list[tuple]:
    """``(id,)`` of the turn's items that name no message yet."""
    return conn.execute("SELECT id FROM made WHERE turn_id = ? AND message_id IS NULL",
                        (turn_id,)).fetchall()


def made_by_replies(conn: sqlite3.Connection) -> list[tuple]:
    """``(id, chat_id, thread_ts, url)`` of every item a reply mentioned."""
    return conn.execute("SELECT id, chat_id, thread_ts, url FROM made WHERE source = 'reply'").fetchall()


def made_without_copy(conn: sqlite3.Connection, chat_id: str, path_like: str) -> list[tuple]:
    """``(id, path)`` of the chat's shared or submitted files not copied yet, by a LIKE pattern (escape ``\\``)."""
    return conn.execute(
        "SELECT id, path FROM made WHERE chat_id = ? AND source IN ('share', 'result') AND copy_path IS NULL "
        "AND path LIKE ? "
        "ESCAPE '\\'", (chat_id, path_like)).fetchall()


def insert_made(conn: sqlite3.Connection, made_id: str, seq: int, chat_id: str, thread_ts: str | None,
                message_id: str | None, turn_id: str | None, kind: str, source: str, path: str | None,
                url: str | None, name: str, title: str | None, mime: str | None, size: int | None, at: str) -> None:
    """Add an item, made and last changed ``at``."""
    conn.execute(
        f"INSERT INTO made ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL)",
        (made_id, seq, chat_id, thread_ts, message_id, turn_id, kind, source, path, url, name, title, mime, size,
         at, at))


def update_made(conn: sqlite3.Connection, made_id: str, after: tuple, seq: int, now: str,
                thread_ts: str | None) -> None:
    """Record an item again; ``after`` is its source, message, turn, bytes, mime and title."""
    conn.execute("UPDATE made SET source = ?, message_id = ?, turn_id = ?, bytes = ?, mime = ?, title = ?, "
                 "seq = ?, updated_at = ?, gone_at = NULL, thread_ts = coalesce(thread_ts, ?) WHERE id = ?",
                 (*after, seq, now, thread_ts, made_id))


def set_made_result(conn: sqlite3.Connection, made_id: str) -> None:
    """Make an item a result."""
    conn.execute("UPDATE made SET source = 'result' WHERE id = ?", (made_id,))


def promote_made_reply(conn: sqlite3.Connection, made_id: str) -> None:
    """Make an item a result if it came from a reply."""
    conn.execute("UPDATE made SET source = 'result' WHERE id = ? AND source = 'reply'", (made_id,))


def set_made_message(conn: sqlite3.Connection, made_id: str, message_id: str) -> None:
    """Point an item at its message."""
    conn.execute("UPDATE made SET message_id = ? WHERE id = ?", (message_id, made_id))


def set_made_copy(conn: sqlite3.Connection, made_id: str, copy_path: str) -> None:
    """Record where an item's copy is."""
    conn.execute("UPDATE made SET copy_path = ? WHERE id = ?", (copy_path, made_id))


def set_made_gone(conn: sqlite3.Connection, made_id: str, gone_at: str | None) -> None:
    """Record since when an item's file is gone; None: it is there."""
    conn.execute("UPDATE made SET gone_at = ? WHERE id = ?", (gone_at, made_id))


def set_made_pinned(conn: sqlite3.Connection, made_id: str, pinned_at: str | None) -> None:
    """Pin an item, or unpin it with None."""
    conn.execute("UPDATE made SET pinned_at = ? WHERE id = ?", (pinned_at, made_id))


def set_made_seq(conn: sqlite3.Connection, ids: list[str], seq: int) -> None:
    """Give the items the seq of the event that announced them."""
    marks = ", ".join("?" * len(ids))
    conn.execute(f"UPDATE made SET seq = ? WHERE id IN ({marks})", (seq, *ids))


def delete_made(conn: sqlite3.Connection, made_id: str) -> None:
    """Remove an item."""
    conn.execute("DELETE FROM made WHERE id = ?", (made_id,))


def submitted_results(conn: sqlite3.Connection) -> list[tuple]:
    """Every thread's results, the oldest first: chat, thread, folder, artifacts, summary and time."""
    return conn.execute(
        "SELECT k.chat_id, k.thread_ts, json_extract(s.spec, '$.cwd'), r.artifacts, r.summary, r.created_at "
        "FROM results r JOIN tasks k ON k.id = r.task_id LEFT JOIN sessions s ON s.id = r.submitted_by "
        "WHERE k.thread_ts IS NOT NULL ORDER BY r.created_at").fetchall()


def chat_exists(conn: sqlite3.Connection, chat_id: str) -> bool:
    """Whether the chat is there."""
    return conn.execute("SELECT 1 FROM chats WHERE id = ?", (chat_id,)).fetchone() is not None


def live_project_chat(conn: sqlite3.Connection, project: str) -> tuple | None:
    """The ``(id,)`` of a project's chat, unless it is retired."""
    return conn.execute("SELECT id FROM chats WHERE kind = 'project' AND retired_at IS NULL AND "
                        "project_name = ?", (project,)).fetchone()
