"""The SQL on what waits for the person, and on what they answered.

Plain functions that take the open connection, or a transaction's
``Writes``. Each runs one statement and hands back what SQLite gives; the
caller makes sense of the rows, and owns the transaction and the events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

if TYPE_CHECKING:
    import sqlite3

    from services.cowork_agent.storm.engine.ports import Writes


def first_waiting_in_thread(conn: sqlite3.Connection | Writes, chat_id: str, ts: str,
                            kinds: Sequence[str]) -> tuple | None:
    """``(kind, title, blocking)`` of the thread's open item that blocks or is of one of ``kinds``, blocking first."""
    return conn.execute(
        f"SELECT kind, title, blocking FROM review_items WHERE chat_id = ? AND thread_ts = ? AND state = 'open' "
        f"AND (blocking = 1 OR kind IN ({', '.join('?' * len(kinds))})) ORDER BY blocking DESC, seq LIMIT 1",
        (chat_id, ts, *kinds)).fetchone()


def asked_in_threads_since(conn: sqlite3.Connection | Writes, chat_id: str, since: str) -> sqlite3.Cursor:
    """``(id, ts, thread title, kind, blocking, title, created_at)`` of each item an agent opened, still open."""
    return conn.execute(
        "SELECT r.id, r.thread_ts, th.title, r.kind, r.blocking, r.title, r.created_at FROM review_items r "
        "JOIN threads th ON th.chat_id = r.chat_id AND th.ts = r.thread_ts WHERE r.chat_id = ? "
        "AND r.state = 'open' AND r.origin IN ('cli', 'agent') AND r.created_at >= ?", (chat_id, since))


def open_counts_by_chat(conn: sqlite3.Connection | Writes) -> sqlite3.Cursor:
    """``(chat_id, how many)``."""
    return conn.execute("SELECT chat_id, count(*) FROM review_items WHERE state = 'open' GROUP BY chat_id")


def open_count_of_thread(conn: sqlite3.Connection | Writes, chat_id: str, ts: str,
                         session_ids: Sequence[str]) -> tuple:
    """How many items of the thread or of its sessions are open."""
    marks = ", ".join("?" * len(session_ids)) or "NULL"
    return conn.execute(f"SELECT count(*) FROM review_items WHERE state = 'open' AND (session_id IN "
                        f"({marks}) OR (chat_id = ? AND thread_ts = ?))", (*session_ids, chat_id, ts)
                        ).fetchone()


def open_ids_of_thread(conn: sqlite3.Connection | Writes, chat_id: str, ts: str,
                       session_ids: Sequence[str]) -> list[tuple]:
    """The open items of the thread or of its sessions."""
    marks = ", ".join("?" * len(session_ids)) or "NULL"
    return conn.execute(f"SELECT id FROM review_items WHERE state = 'open' AND (session_id IN ({marks}) OR "
                        "(chat_id = ? AND thread_ts = ?))", (*session_ids, chat_id, ts)).fetchall()


def delete_loop_breakers(conn: Writes, thread_scope: str, session_scopes: Sequence[str]) -> None:
    marks = ", ".join("?" * len(session_scopes)) or "NULL"
    conn.execute(f"DELETE FROM loop_breaker WHERE scope = ? OR scope IN ({marks})",
                 (thread_scope, *session_scopes))


#: An item's columns, in the order ``storm/review/items.py`` (``view``) reads them.
ITEM_COLUMNS = ("id, seq, kind, state, risk, risk_reasons, blocking, title, why, detail, options, chat_id, thread_ts, "
                "session_id, run_id, turn_id, epoch, origin, parked, created_at, expires_at, decision, decided_by, "
                "decided_at, delivery, annotations, subject, native")


def _answered_by_reply(ask_kinds: Iterable[str]) -> str:
    """SQL, true for the open items a person's message closes where they wrote it: an agent's
    asks (``ask_kinds``), and a CLI's calls (a held one is denied with a note). Not a
    proposal (a project, a job): words can't make one."""
    return (f"((origin = 'agent' AND kind IN ({', '.join(repr(k) for k in sorted(ask_kinds))})) "
            "OR (origin = 'cli' AND kind IN ('permission', 'question')))")


# ── review items ─────────────────────────────────────────────────────────


def item(conn: sqlite3.Connection | Writes, item_id: str) -> tuple | None:
    return conn.execute(f"SELECT {ITEM_COLUMNS} FROM review_items WHERE id = ?", (item_id,)).fetchone()


def item_state(conn: sqlite3.Connection | Writes, item_id: str) -> tuple | None:
    return conn.execute("SELECT state FROM review_items WHERE id = ?", (item_id,)).fetchone()


def item_ids(conn: sqlite3.Connection | Writes, item_id: str) -> tuple | None:
    """The chat, session, thread, turn, run and epoch an item belongs to."""
    return conn.execute(
        "SELECT chat_id, session_id, thread_ts, turn_id, run_id, epoch FROM review_items WHERE id = ?",
        (item_id,)).fetchone()


def item_urgency(conn: sqlite3.Connection | Writes, seq: int) -> tuple | None:
    return conn.execute("SELECT urgency FROM review_items WHERE seq = ?", (seq,)).fetchone()


def items_page(conn: sqlite3.Connection | Writes, *, state: str | None, kind: str | None, chat: str | None,
               thread: str | None, session: str | None, before_seq: int | None, after_seq: int, limit: int,
               queue: bool, urgency: Any = None) -> list[tuple]:
    """Items outside deleted threads, by seq; with ``queue`` by urgency first, after the item
    of ``after_seq`` with ``urgency``."""
    where = ["(:state IS NULL OR state = :state)", "(:kind IS NULL OR kind = :kind)",
             "(:chat IS NULL OR chat_id = :chat)", "(:thread IS NULL OR thread_ts = :thread)",
             "(:session IS NULL OR session_id = :session)", "(:before IS NULL OR seq < :before)",
             "NOT EXISTS (SELECT 1 FROM threads d WHERE d.chat_id = review_items.chat_id "
             "AND d.ts = review_items.thread_ts AND d.deleted_at IS NOT NULL)"]
    params = {"state": state, "kind": kind, "chat": chat, "thread": thread, "session": session,
              "before": before_seq, "after": after_seq, "limit": limit}
    if queue and after_seq:
        where.append("(urgency, seq) > (:urgency, :after)")
        params["urgency"] = urgency
    elif after_seq:
        where.append("seq > :after")
    order = "urgency, seq" if queue else "seq"
    return conn.execute(f"SELECT {ITEM_COLUMNS} FROM review_items WHERE {' AND '.join(where)} "
                        f"ORDER BY {order} LIMIT :limit", params).fetchall()


def insert_item(conn: sqlite3.Connection | Writes, row: Sequence[Any]) -> None:
    """``row`` in the order of ``ITEM_COLUMNS``."""
    conn.execute(f"INSERT INTO review_items ({ITEM_COLUMNS}) VALUES ({', '.join('?' * len(row))})", row)


def park_open_item(conn: sqlite3.Connection | Writes, item_id: str, expires_at: str) -> int:
    return conn.execute("UPDATE review_items SET parked = 1, expires_at = ? WHERE id = ? AND state = 'open'",
                        (expires_at, item_id)).rowcount


def withdraw_open_item(conn: sqlite3.Connection | Writes, item_id: str) -> int:
    return conn.execute("UPDATE review_items SET state = 'withdrawn' WHERE id = ? AND state = 'open'",
                        (item_id,)).rowcount


def expire_open_item(conn: sqlite3.Connection | Writes, item_id: str) -> int:
    return conn.execute("UPDATE review_items SET state = 'expired' WHERE id = ? AND state = 'open'",
                        (item_id,)).rowcount


def expire_item(conn: sqlite3.Connection | Writes, item_id: str) -> None:
    """Whatever its state."""
    conn.execute("UPDATE review_items SET state = 'expired' WHERE id = ?", (item_id,))


def decide_open_item(conn: sqlite3.Connection | Writes, item_id: str, *, decision: str, decided_by: str,
                     decided_at: str, delivery: str | None) -> int:
    """``decision`` and ``decided_by`` are JSON texts."""
    return conn.execute("UPDATE review_items SET state = 'decided', decision = json(?), decided_by = json(?), "
                        "decided_at = ?, delivery = ? WHERE id = ? AND state = 'open'",
                        (decision, decided_by, decided_at, delivery, item_id)).rowcount


def open_items_a_message_answers(conn: sqlite3.Connection | Writes, ask_kinds: Iterable[str], session_id: str,
                                 chat_id: str | None, thread_ts: str | None) -> list[tuple]:
    """The session's, and those of the thread or timeline it is in."""
    return conn.execute(f"SELECT id, origin, title, session_id, kind FROM review_items WHERE state = 'open' AND "
                        f"{_answered_by_reply(ask_kinds)} AND (session_id = ? OR (chat_id = ? AND thread_ts IS ?)) "
                        "ORDER BY seq", (session_id, chat_id, thread_ts)).fetchall()


def open_thread_items_a_message_answers(conn: sqlite3.Connection | Writes, ask_kinds: Iterable[str], chat_id: str,
                                        thread_ts: str) -> list[tuple]:
    return conn.execute(f"SELECT id FROM review_items WHERE state = 'open' AND {_answered_by_reply(ask_kinds)} "
                        "AND chat_id = ? AND thread_ts = ? ORDER BY seq", (chat_id, thread_ts)).fetchall()


def agent_ask(conn: sqlite3.Connection | Writes, item_id: str) -> tuple | None:
    """Its session, kind, title and command, if an agent asked it."""
    return conn.execute("SELECT session_id, kind, title, json_extract(detail, '$.command') FROM review_items "
                        "WHERE id = ? AND origin = 'agent'", (item_id,)).fetchone()


def other_open_agent_asks(conn: sqlite3.Connection | Writes, session_id: str, kind: str, item_id: str) -> list[tuple]:
    return conn.execute("SELECT id, title, json_extract(detail, '$.command') FROM review_items WHERE session_id = ? "
                        "AND origin = 'agent' AND kind = ? AND state = 'open' AND id <> ? ORDER BY seq",
                        (session_id, kind, item_id)).fetchall()


def other_open_parked_items(conn: sqlite3.Connection | Writes, session_id: str, item_id: str) -> list[tuple]:
    return conn.execute("SELECT id, kind, json_extract(detail, '$.input_sha256') FROM review_items "
                        "WHERE session_id = ? AND state = 'open' AND parked = 1 AND id <> ?",
                        (session_id, item_id)).fetchall()


def asked_about_subject(conn: sqlite3.Connection | Writes, subject: str | None) -> tuple | None:
    """The item on ``subject`` that is open or decided."""
    return conn.execute("SELECT id FROM review_items WHERE subject = ? AND state IN ('open', 'decided')",
                        (subject,)).fetchone()


def open_pool_usage_items(conn: sqlite3.Connection | Writes, pool: str | None) -> list[tuple]:
    return conn.execute("SELECT id FROM review_items WHERE kind = 'usage' AND state = 'open' "
                        "AND json_extract(detail, '$.pool') = ? AND json_extract(detail, '$.limit') IS NULL",
                        (pool,)).fetchall()


def item_of_request(conn: sqlite3.Connection | Writes, session_id: str, request_id: str) -> tuple | None:
    """Whether a session's CLI request opened an item."""
    return conn.execute("SELECT 1 FROM review_items WHERE session_id = ? AND json_extract(native, '$.request_id') = ?",
                        (session_id, request_id)).fetchone()


def open_suggestion(conn: sqlite3.Connection | Writes, scope: str) -> tuple | None:
    return conn.execute(
        "SELECT 1 FROM review_items WHERE kind = 'suggestion' AND state = 'open' AND "
        "json_extract(detail, '$.scope') = ?", (scope,)).fetchone()


def items_past_due(conn: sqlite3.Connection | Writes, now: str) -> list[tuple]:
    return conn.execute("SELECT id, kind, title, session_id, blocking, origin FROM review_items WHERE state = 'open' "
                        "AND expires_at IS NOT NULL AND expires_at <= ?", (now,)).fetchall()


def next_item_expiry(conn: sqlite3.Connection | Writes) -> tuple:
    return conn.execute("SELECT min(expires_at) FROM review_items WHERE state = 'open' AND "
                        "expires_at IS NOT NULL").fetchone()


# ── the loop breaker ─────────────────────────────────────────────────────


def loop_count(conn: sqlite3.Connection | Writes, scope: str) -> tuple | None:
    """The last denied action in ``scope``, its streak, and all denials."""
    return conn.execute("SELECT action, streak, denials FROM loop_breaker WHERE scope = ?", (scope,)).fetchone()


def save_loop_count(conn: sqlite3.Connection | Writes, *, scope: str, action: str, streak: int, denials: int,
                    updated_at: str) -> None:
    conn.execute("INSERT INTO loop_breaker (scope, action, streak, denials, updated_at) VALUES (?, ?, ?, ?, ?) "
                 "ON CONFLICT (scope) DO UPDATE SET action = excluded.action, streak = excluded.streak, "
                 "denials = excluded.denials, updated_at = excluded.updated_at",
                 (scope, action, streak, denials, updated_at))


# ── integrity records ────────────────────────────────────────────────────


def sessions_with_baseline(conn: sqlite3.Connection | Writes, roles: Sequence[str], path: str,
                           kind: str) -> sqlite3.Cursor:
    """The live sessions of ``roles`` that have the baseline's marker row (``path``, ``kind``), oldest first."""
    marks = ", ".join("?" * len(roles))
    return conn.execute(
        f"SELECT s.id FROM sessions s WHERE s.retired_at IS NULL AND s.role IN ({marks}) AND EXISTS ("
        "SELECT 1 FROM integrity_baselines b WHERE b.session_id = s.id AND b.path = ? AND b.kind = ?) "
        "ORDER BY s.created_at", (*roles, path, kind))


def integrity_row(conn: sqlite3.Connection | Writes, session_id: str, path: str, kind: str) -> tuple | None:
    """Whether the session has this row."""
    return conn.execute("SELECT 1 FROM integrity_baselines WHERE session_id = ? AND path = ? AND kind = ?",
                        (session_id, path, kind)).fetchone()


def integrity_rows_except(conn: sqlite3.Connection | Writes, session_id: str, kind: str,
                          other_kind: str) -> sqlite3.Cursor:
    """The session's rows of every kind but these two."""
    return conn.execute(
        "SELECT path, sha256, kind FROM integrity_baselines WHERE session_id = ? AND kind NOT IN (?, ?)",
        (session_id, kind, other_kind))


def integrity_rows_of_kind(conn: sqlite3.Connection | Writes, session_id: str, kind: str) -> sqlite3.Cursor:
    return conn.execute(
        "SELECT path, sha256 FROM integrity_baselines WHERE session_id = ? AND kind = ?",
        (session_id, kind))


def integrity_rows_seen(conn: sqlite3.Connection | Writes, session_id: str, kind: str) -> sqlite3.Cursor:
    """Those whose item the person decided."""
    return conn.execute(
        "SELECT b.path, b.sha256 FROM integrity_baselines b JOIN review_items r ON r.id = b.accepted_from_item "
        "WHERE b.session_id = ? AND b.kind = ? AND r.state = 'decided'", (session_id, kind))


def insert_integrity_rows(conn: sqlite3.Connection, rows: Iterable[tuple[str, str, str | None, str]]) -> None:
    """``rows`` of session, path, sha256 and kind."""
    conn.executemany(
        "INSERT INTO integrity_baselines (session_id, path, sha256, kind) VALUES (?, ?, ?, ?)",
        rows)


def replace_integrity_hash(conn: sqlite3.Connection | Writes, *, session_id: str, paths: tuple[str, str], old: str,
                           new: str) -> None:
    conn.execute("UPDATE integrity_baselines SET sha256 = ? WHERE session_id = ? AND path IN (?, ?) "
                 "AND sha256 = ?", (new, session_id, *paths, old))


def save_integrity_report(conn: sqlite3.Connection | Writes, *, session_id: str, path: str, sha256: str | None,
                          kind: str, item_id: str | None) -> None:
    conn.execute("INSERT INTO integrity_baselines (session_id, path, sha256, kind, accepted_from_item) "
                 "VALUES (?, ?, ?, ?, ?) ON CONFLICT (session_id, path) DO UPDATE SET sha256 = excluded.sha256, "
                 "accepted_from_item = excluded.accepted_from_item",
                 (session_id, path, sha256, kind, item_id))


def delete_integrity_rows(conn: sqlite3.Connection, keys: Iterable[tuple[str, str, str]]) -> None:
    """``keys`` of session, path and kind."""
    conn.executemany("DELETE FROM integrity_baselines WHERE session_id = ? AND path = ? AND kind = ?", keys)


def last_integrity_item_by_path(conn: sqlite3.Connection | Writes, session_id: str) -> sqlite3.Cursor:
    """Each path the session's integrity items listed, with the seq of the last one."""
    return conn.execute(
        "SELECT json_extract(c.value, '$.path'), max(r.seq) FROM review_items r, json_each(r.detail, '$.changes') c "
        "WHERE r.session_id = ? AND r.kind = 'integrity' GROUP BY 1", (session_id,))


def open_items_of_sessions(conn: sqlite3.Connection | Writes, session_ids: Sequence[str]) -> list[tuple]:
    """``(id,)`` of the open review items the sessions asked for."""
    marks = ", ".join("?" * len(session_ids))
    return conn.execute(f"SELECT id FROM review_items WHERE state = 'open' AND session_id IN "
                        f"({marks})", session_ids).fetchall()


def open_items_of_chat(conn: sqlite3.Connection | Writes, chat_id: str) -> sqlite3.Cursor:
    return conn.execute(
        "SELECT id, thread_ts, kind, risk, blocking, title, created_at FROM review_items WHERE chat_id = ? "
        "AND state = 'open' ORDER BY urgency, seq", (chat_id,))


def open_blocking_item(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    return conn.execute("SELECT 1 FROM review_items WHERE chat_id = ? AND state = 'open' AND blocking = 1 LIMIT 1",
                        (chat_id,)).fetchone()


def open_items_of_thread(conn: sqlite3.Connection | Writes, chat_id: str, thread_ts: str) -> list[tuple]:
    """The title of each, and whether it blocks; the oldest first."""
    return conn.execute("SELECT title, blocking FROM review_items WHERE chat_id = ? AND thread_ts = ? "
                        "AND state = 'open' ORDER BY seq", (chat_id, thread_ts)).fetchall()


def open_ask_item_of_session(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """Whether a question, approval or action the session asked for is open."""
    return conn.execute(
        "SELECT 1 FROM review_items WHERE session_id = ? AND state = 'open' AND kind IN ('question', 'approval', "
        "'action') LIMIT 1", (session_id,)).fetchone()


def title_and_decision(conn: sqlite3.Connection | Writes, item_id: str) -> tuple | None:
    return conn.execute("SELECT title, decision FROM review_items WHERE id = ?", (item_id,)).fetchone()


def open_limit_card(conn: sqlite3.Connection | Writes, pool_id: str) -> tuple | None:
    """The open item that says the account reached its limit."""
    return conn.execute("SELECT id FROM review_items WHERE kind = 'usage' AND state = 'open' "
                        "AND json_extract(detail, '$.pool') = ? AND json_extract(detail, '$.limit') = 'closed'",
                        (pool_id,)).fetchone()


def raised(conn: sqlite3.Connection | Writes, subject: str) -> tuple | None:
    """``(1,)`` when an item with this ``subject`` is open or decided."""
    return conn.execute("SELECT 1 FROM review_items WHERE subject = ? AND state IN ('open', 'decided')",
                        (subject,)).fetchone()
