"""The SQL on the person's standing answers.

Plain functions that take the open connection, or a transaction's
``Writes``. Each runs one statement and hands back what SQLite gives; the
caller makes sense of the rows, and owns the transaction and the events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

if TYPE_CHECKING:
    import sqlite3

    from services.cowork_agent.storm.engine.ports import Writes


RULE_COLUMNS = ("id, seq, scope, project_pid, thread_ts, tool, match, effect, sentence, tier, from_item, created_at, "
                "expires_at, revoked_at, uses")


def insert_rule(conn: sqlite3.Connection | Writes, *, rule_id: str, seq: int, scope: str, project_pid: str | None,
                thread_ts: str | None, tool: str, match: str, effect: str, sentence: str, tier: str,
                from_item: str | None, client_id: str | None, created_at: str) -> None:
    """``match`` is a JSON text."""
    conn.execute("INSERT INTO rules (id, seq, scope, project_pid, thread_ts, tool, match, effect, sentence, tier, "
                 "from_item, client_id, created_at) VALUES (?, ?, ?, ?, ?, ?, json(?), ?, ?, ?, ?, ?, ?)",
                 (rule_id, seq, scope, project_pid, thread_ts, tool, match, effect, sentence,
                  tier, from_item, client_id, created_at))


def rule(conn: sqlite3.Connection | Writes, rule_id: str) -> tuple | None:
    return conn.execute(f"SELECT {RULE_COLUMNS} FROM rules WHERE id = ?", (rule_id,)).fetchone()


def rule_by_client_id(conn: sqlite3.Connection | Writes, client_id: str) -> tuple | None:
    return conn.execute(f"SELECT {RULE_COLUMNS} FROM rules WHERE client_id = ?", (client_id,)).fetchone()


def rules_in_force(conn: sqlite3.Connection | Writes, *, after_seq: int, limit: int) -> list[tuple]:
    return conn.execute(f"SELECT {RULE_COLUMNS} FROM rules WHERE revoked_at IS NULL AND seq > ? ORDER BY seq LIMIT ?",
                        (after_seq, limit)).fetchall()


def rules_that_apply(conn: sqlite3.Connection | Writes, project_pid: str | None, thread_ts: str | None) -> list[tuple]:
    """In force: the workspace's, the project's, and those of a thread outside any project."""
    return conn.execute("SELECT id, scope, effect, tool, match, sentence, tier, project_pid, thread_ts, from_item, "
                        "expires_at FROM rules WHERE revoked_at IS NULL AND (scope = 'workspace' OR project_pid = ? "
                        "OR (scope = 'thread' AND project_pid IS NULL AND thread_ts = ?))",
                        (project_pid, thread_ts)).fetchall()


def revoke_rule(conn: sqlite3.Connection | Writes, rule_id: str, revoked_at: str) -> None:
    conn.execute("UPDATE rules SET revoked_at = ? WHERE id = ?", (revoked_at, rule_id))


def revoke_default_rule(conn: sqlite3.Connection | Writes, rule_id: str, revoked_at: str) -> int:
    return conn.execute("INSERT INTO default_rule_revocations (id, revoked_at) VALUES (?, ?) ON CONFLICT (id) "
                        "DO NOTHING", (rule_id, revoked_at)).rowcount


def default_rule_revocations(conn: sqlite3.Connection | Writes) -> list[tuple]:
    return conn.execute("SELECT id, revoked_at FROM default_rule_revocations").fetchall()


def revoked_default_rules(conn: sqlite3.Connection | Writes) -> list[tuple]:
    return conn.execute("SELECT id FROM default_rule_revocations").fetchall()
