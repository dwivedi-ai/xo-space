"""SQL of the Deploy panel: the thread where an agent prepares a project for Launchpad.

Each function runs one statement on the connection it is given: the open
one, or the transaction of the caller (``Tx``, ``Writes``), which executes
the same way. Opening transactions, and what a row means, is the caller's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3


def latest_thread_by_client(conn: sqlite3.Connection, chat_id: str, client_like: str) -> tuple | None:
    """The ``(ts,)`` of the chat's latest thread whose root message's client id matches a LIKE pattern."""
    return conn.execute("SELECT t.ts FROM threads t JOIN messages m ON m.id = t.ts "
                        "WHERE t.chat_id = ? AND m.client_id LIKE ? ORDER BY m.seq DESC LIMIT 1",
                        (chat_id, client_like)).fetchone()


def message_by_client(conn: sqlite3.Connection, chat_id: str, client_id: str) -> tuple | None:
    """The ``(id,)`` of the chat's message with that client id."""
    return conn.execute("SELECT id FROM messages WHERE chat_id = ? AND client_id = ?", (chat_id, client_id)).fetchone()
