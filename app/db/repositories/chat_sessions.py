"""What the chats read and write about their sessions, on the tables the
engine owns (``sessions``, ``wakes``, ``turns``, ``events``).

Plain functions that take the open connection, or a transaction's
``Writes``. Each runs one statement and hands back what SQLite gives; the
caller makes sense of the rows, and owns the transaction and the events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

from app.db.repositories.messages import in_shown_thread

if TYPE_CHECKING:
    import sqlite3

    from services.cowork_agent.storm.engine.ports import Writes


def paused_and_status(conn: sqlite3.Connection | Writes, session_id: str | None) -> tuple | None:
    return conn.execute("SELECT paused, status FROM sessions WHERE id = ?", (session_id,)).fetchone()


def running_turn(conn: sqlite3.Connection | Writes, session_id: str | None) -> tuple | None:
    """A row when a turn of the session is running."""
    return conn.execute("SELECT 1 FROM turns WHERE session_id = ? AND status = 'running' LIMIT 1",
                        (session_id,)).fetchone()


def running_run(conn: sqlite3.Connection | Writes, session_id: str | None) -> tuple | None:
    """A row when a background run of the session is running."""
    return conn.execute("SELECT 1 FROM runs WHERE session_id = ? AND state = 'running' LIMIT 1",
                        (session_id,)).fetchone()


def pending_wake(conn: sqlite3.Connection | Writes, session_id: str | None) -> tuple | None:
    """A row when an input of the session is queued or taken."""
    return conn.execute("SELECT 1 FROM wakes WHERE session_id = ? AND state IN ('queued', 'taken') LIMIT 1",
                        (session_id,)).fetchone()


def last_turn_status(conn: sqlite3.Connection | Writes, session_id: str | None) -> tuple | None:
    return conn.execute("SELECT status FROM turns WHERE session_id = ? ORDER BY rowid DESC LIMIT 1",
                        (session_id,)).fetchone()


def requeued_by_unjudged_turn(conn: sqlite3.Connection | Writes, session_id: str | None) -> tuple | None:
    """How many wakes the last finished turn requeued; no row when its input was judged already."""
    return conn.execute(
        "SELECT coalesce(json_array_length(data, '$.wakes_requeued'), 0) FROM events "
        "WHERE session_id = ? AND type = 'turn.finished' AND seq > coalesce(("
        "SELECT json_extract(data, '$.through') FROM events WHERE session_id = ? AND type = 'input.ended' "
        "ORDER BY seq DESC LIMIT 1), 0) ORDER BY seq DESC LIMIT 1", (session_id, session_id)).fetchone()


def session_status(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute("SELECT status FROM sessions WHERE id = ?", (session_id,)).fetchone()


def last_queued_event(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """The data of the last ``session`` event that said ``queued``, a retirement's aside."""
    return conn.execute("SELECT data FROM events WHERE session_id = ? AND type = 'session' AND "
                        "json_extract(data, '$.status') = 'queued' AND coalesce(json_extract(data, '$.reason'), '') "
                        "<> 'retired' ORDER BY seq DESC LIMIT 1", (session_id,)).fetchone()


def last_session_event(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """The data of the last ``session`` event."""
    return conn.execute("SELECT data FROM events WHERE session_id = ? AND type = 'session' ORDER BY seq DESC LIMIT 1",
                        (session_id,)).fetchone()


def last_turn_start_of_role(conn: sqlite3.Connection | Writes, chat_id: str, role: str) -> tuple:
    return conn.execute("SELECT max(t.started_at) FROM turns t JOIN sessions s ON s.id = t.session_id "
                        "WHERE s.chat_id = ? AND s.role = ?", (chat_id, role)).fetchone()


def last_turn_start_of_workspace_coordinator(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple:
    return conn.execute("SELECT max(t.started_at) FROM turns t JOIN sessions s ON s.id = t.session_id "
                        "WHERE s.chat_id = ? AND s.role = 'workspace-coordinator'", (chat_id,)).fetchone()


def events_of_type_since(conn: sqlite3.Connection | Writes, event_type: str, since: str) -> sqlite3.Cursor:
    """``(ts, data)`` of each, oldest first."""
    return conn.execute("SELECT ts, data FROM events WHERE type = ? AND ts >= ? ORDER BY seq", (event_type, since))


def record_process(conn: Writes, row: Sequence[Any]) -> None:
    """``row`` is the whole ``procs`` row, in the table's order."""
    conn.execute("INSERT OR REPLACE INTO procs VALUES (?, ?, ?, ?, ?, ?)", row)


def agent_and_role(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute("SELECT agent, role FROM sessions WHERE id = ?", (session_id,)).fetchone()


def last_turn_end(conn: sqlite3.Connection | Writes, session_id: str) -> tuple:
    return conn.execute("SELECT max(ended_at) FROM turns WHERE session_id = ?", (session_id,)).fetchone()


def live_run_count(conn: sqlite3.Connection | Writes, session_ids: Sequence[str]) -> tuple:
    marks = ", ".join("?" * len(session_ids)) or "NULL"
    return conn.execute(f"SELECT count(*) FROM runs WHERE session_id IN ({marks}) "
                        "AND state IN ('running', 'waiting')", session_ids).fetchone()


def queued_wake_count(conn: sqlite3.Connection | Writes, session_ids: Sequence[str]) -> tuple:
    """How many inputs wait for the sessions, requeued ones too."""
    marks = ", ".join("?" * len(session_ids)) or "NULL"
    return conn.execute(f"SELECT count(*) FROM wakes WHERE session_id IN ({marks}) "
                        "AND state IN ('queued', 'requeued')", session_ids).fetchone()


def ids_of_thread(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> sqlite3.Cursor:
    """Every session the thread had, oldest first."""
    return conn.execute("SELECT id FROM sessions WHERE chat_id = ? AND thread_ts = ? ORDER BY seq", (chat_id, ts))


def delete_thread_events(conn: Writes, chat_id: str, ts: str, session_ids: Sequence[str], *, kept: Sequence[str],
                         kept_prefixes: Sequence[str], limit: int) -> int:
    """Delete up to ``limit`` events of the thread and its sessions, except the ``kept`` types, those that start
    with a kept prefix, and the store's newest; how many."""
    marks = ", ".join("?" * len(session_ids)) or "NULL"
    kept_marks = ", ".join("?" * len(kept))
    families = " ".join("AND type NOT GLOB ?" for _ in kept_prefixes)
    return conn.execute(
        "DELETE FROM events WHERE seq IN (SELECT seq FROM events WHERE ((chat_id = ? AND thread_ts = ?) OR "
        f"session_id IN ({marks})) AND type NOT IN ({kept_marks}) {families} "
        "AND seq < (SELECT max(seq) FROM events) LIMIT ?)",
        (chat_id, ts, *session_ids, *kept, *(f"{p}*" for p in kept_prefixes), limit)).rowcount


def delete_root_message_events(conn: Writes, chat_id: str, message_id: str) -> None:
    """The events on the timeline about the message that roots a thread."""
    conn.execute("DELETE FROM events WHERE chat_id = ? AND thread_ts IS NULL AND type IN ('message', "
                 "'message.updated', 'reaction') AND (json_extract(data, '$.id') = ? "
                 "OR json_extract(data, '$.message_id') = ?)",
                 (chat_id, message_id, message_id))


def delete_rows_of_sessions(conn: Writes, session_ids: Sequence[str]) -> None:
    """The sessions' inputs, grants, comms tokens and integrity baselines; their runs stay (what their turns did)."""
    marks = ", ".join("?" * len(session_ids)) or "NULL"
    for table in ("wakes", "grants", "comms_tokens", "integrity_baselines"):
        conn.execute(f"DELETE FROM {table} WHERE session_id IN ({marks})", session_ids)


def retire_all(conn: Writes, session_ids: Sequence[str], at: str) -> list[tuple]:
    """Retire those not retired yet: ``(id, status, epoch)`` of each."""
    marks = ", ".join("?" * len(session_ids)) or "NULL"
    return conn.execute(
        f"UPDATE sessions SET retired_at = ?, updated_at = ? WHERE id IN ({marks}) AND retired_at IS NULL "
        "RETURNING id, status, epoch", (at, at, *session_ids)).fetchall()


def integrity_target(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """What the integrity check needs of a session and its thread's worktree."""
    return conn.execute(
        "SELECT s.role, json_extract(s.spec, '$.cwd'), s.chat_id, s.thread_ts, s.retired_at IS NOT NULL, "
        "t.worktree_path, t.base_commit FROM sessions s LEFT JOIN threads t ON t.chat_id = s.chat_id "
        "AND t.ts = s.thread_ts WHERE s.id = ?", (session_id,)).fetchone()


def any_turn(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute("SELECT 1 FROM turns WHERE session_id = ? LIMIT 1", (session_id,)).fetchone()


def tool_calls_of_kinds(conn: sqlite3.Connection | Writes, session_id: str, after_seq: int,
                        kinds: Sequence[str]) -> list[tuple]:
    """The session's recorded tool calls of ``kinds``, latest first."""
    marks = ", ".join("?" * len(kinds))
    return conn.execute(
        "SELECT seq, turn_id, run_id, json_extract(data, '$.tool'), json_extract(data, '$.title'), "
        "json_extract(data, '$.kind'), json_extract(data, '$.target') FROM events WHERE session_id = ? AND "
        f"type = 'step.tool' AND seq > ? AND json_extract(data, '$.kind') IN ({marks}) ORDER BY seq DESC",
        (session_id, after_seq, *kinds)).fetchall()


#: The columns ``store.db.event_from_row`` reads, in its order (``store.db.EVENT_COLUMNS``).
EVENT_COLUMNS = "seq, ts, type, data, chat_id, session_id, thread_ts, turn_id, run_id, epoch"


def event_page(conn: sqlite3.Connection | Writes, *, after: int, before: int | None, chat: str | None,
               session: str | None, limit: int, newest: bool) -> list[tuple]:
    """The events after ``after``, and before ``before``, of the chat and session given. ``newest``: the last
    ``limit`` of them, latest first, rather than the first."""
    # Only the filters given go in the SQL: ``(:session IS NULL OR session_id
    # = :session)`` can't use an index, and walks the whole log by seq. With
    # both, the session's index is read (``+`` keeps SQLite off the chat's,
    # which would walk every event of the chat): a session is in one chat.
    where = ["seq > :after"] + [clause for clause, value in (
        ("seq < :before", before), ("+chat_id = :chat" if session else "chat_id = :chat", chat),
        ("session_id = :session", session)) if value is not None]
    return conn.execute(
        f"SELECT {EVENT_COLUMNS} FROM events WHERE {' AND '.join(where)} "
        f"ORDER BY seq {'DESC' if newest else 'ASC'} LIMIT :limit",
        {"after": after, "before": before, "chat": chat, "session": session,
         "limit": limit}).fetchall()


def events_of_turns_before(conn: sqlite3.Connection | Writes, turn_ids: Sequence[str], seq: int) -> list[tuple]:
    marks = ", ".join("?" * len(turn_ids))
    return conn.execute(f"SELECT {EVENT_COLUMNS} FROM events WHERE turn_id IN ({marks}) AND seq < ? "
                        "ORDER BY seq", (*turn_ids, seq)).fetchall()


def time_of_last_event_up_to(conn: sqlite3.Connection | Writes, seq: int) -> tuple | None:
    return conn.execute("SELECT ts FROM events WHERE seq <= ? ORDER BY seq DESC LIMIT 1", (seq,)).fetchone()


def time_of_first_event(conn: sqlite3.Connection | Writes) -> tuple | None:
    """None when the store's very first event was pruned."""
    return conn.execute("SELECT ts FROM events WHERE seq = 1").fetchone()


def sessions_of_deleted_threads(conn: sqlite3.Connection | Writes) -> sqlite3.Cursor:
    return conn.execute(
        "SELECT s.id FROM sessions s JOIN threads t ON t.chat_id = s.chat_id AND t.ts = s.thread_ts "
        "WHERE t.deleted_at IS NOT NULL")


def live_coordinator_session(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    return conn.execute("SELECT id FROM sessions WHERE chat_id = ? AND role LIKE '%-coordinator' AND "
                        "retired_at IS NULL ORDER BY seq DESC LIMIT 1", (chat_id,)).fetchone()


def session_spec(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute(
        "SELECT spec FROM sessions WHERE id = ?", (session_id,)).fetchone()


def session_places(conn: sqlite3.Connection | Writes, session_ids: Sequence[str]) -> sqlite3.Cursor:
    """``(id, its chat's kind, its chat's project, thread_ts)`` of each session."""
    marks = ", ".join("?" * len(session_ids))
    return conn.execute(
        f"SELECT s.id, c.kind, c.project_name, s.thread_ts FROM sessions s LEFT JOIN chats c ON c.id = s.chat_id "
        f"WHERE s.id IN ({marks})", session_ids)


#: ``(id, agent, role, cwd, spec, paused, whether it is retired)``: a session as plain chat reads it.
_SELECT_PLAIN_SESSION = ("SELECT id, agent, role, json_extract(spec, '$.cwd'), spec, paused, retired_at IS NOT NULL "
                         "FROM sessions")


def plain_session(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute(f"{_SELECT_PLAIN_SESSION} WHERE id = ?", (session_id,)).fetchone()


def plain_session_by_native_id(conn: sqlite3.Connection | Writes, native_id: str) -> tuple | None:
    """The newest that isn't retired."""
    return conn.execute(
        f"{_SELECT_PLAIN_SESSION} WHERE native_id = ? AND retired_at IS NULL ORDER BY seq DESC LIMIT 1",
        (native_id,)).fetchone()


def only_retired_session_of_native_id(conn: sqlite3.Connection | Writes, native_id: str) -> tuple | None:
    """A retired session with this native id, when no live one has it."""
    return conn.execute(
        "SELECT id FROM sessions WHERE native_id = ? AND retired_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM "
        "sessions WHERE native_id = ? AND retired_at IS NULL) LIMIT 1", (native_id, native_id)).fetchone()


def other_session_of_native_id(conn: sqlite3.Connection | Writes, native_id: str, session_id: str) -> tuple | None:
    return conn.execute("SELECT id FROM sessions WHERE native_id = ? AND id <> ?",
                        (native_id, session_id)).fetchone()


def set_native_id(w: Writes, session_id: str, native_id: str) -> None:
    w.execute("UPDATE sessions SET native_id = ? WHERE id = ?", (native_id, session_id))


def running_turns(conn: sqlite3.Connection | Writes) -> list[tuple]:
    """``(session_id, agent, role, chat_id, thread_ts, turn id, origin, started_at)``, oldest first."""
    return conn.execute(
        "SELECT t.session_id, s.agent, s.role, s.chat_id, s.thread_ts, t.id, t.origin, t.started_at FROM turns t "
        "JOIN sessions s ON s.id = t.session_id WHERE t.status = 'running' ORDER BY t.started_at, t.id").fetchall()


def wake_state(conn: sqlite3.Connection | Writes, wake_id: str) -> tuple | None:
    return conn.execute("SELECT state FROM wakes WHERE id = ?", (wake_id,)).fetchone()


def wake_session_and_state(conn: sqlite3.Connection | Writes, wake_id: str) -> tuple | None:
    return conn.execute("SELECT session_id, state FROM wakes WHERE id = ?",
                        (wake_id,)).fetchone()


def wake_turn(conn: sqlite3.Connection | Writes, wake_id: str) -> tuple | None:
    """``(turn_id,)``: the turn that took the wake, None in it while it waits."""
    return conn.execute("SELECT turn_id FROM wakes WHERE id = ?",
                        (wake_id,)).fetchone()


def retire_of_removed_project(conn: sqlite3.Connection | Writes, chat_id: str, at: str) -> list[tuple]:
    """Retire the chat's current sessions; ``(id, status, epoch)`` of each."""
    return conn.execute(
        "UPDATE sessions SET retired_at = ?, retired_reason = 'project_removed', updated_at = ? WHERE chat_id = ? "
        "AND retired_at IS NULL RETURNING id, status, epoch", (at, at, chat_id)).fetchall()


def drop_queued_wakes(conn: sqlite3.Connection | Writes, session_id: str, at: str) -> list[tuple]:
    """Drop the session's queued wakes; ``(id,)`` of each."""
    return conn.execute(
        "UPDATE wakes SET state = 'dropped', done_at = ? WHERE session_id = ? AND state = 'queued' RETURNING id",
        (at, session_id)).fetchall()


def set_status(conn: sqlite3.Connection | Writes, session_id: str, status: str) -> None:
    conn.execute("UPDATE sessions SET status = ? WHERE id = ?", (status, session_id))


def latest_running_turn(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute("SELECT id FROM turns WHERE session_id = ? AND status = 'running' ORDER BY started_at DESC "
                        "LIMIT 1", (session_id,)).fetchone()


def agent_ms(conn: sqlite3.Connection | Writes, session_ids: Sequence[str]) -> list[tuple]:
    """``(session_id, its turns' time in ms)`` of each session that had a turn."""
    marks = ", ".join("?" * len(session_ids)) or "NULL"
    return conn.execute(f"SELECT session_id, coalesce(sum(wall_ms), 0) FROM turns WHERE session_id IN "
                        f"({marks}) GROUP BY session_id", session_ids).fetchall()


def shares_since(conn: sqlite3.Connection | Writes, session_id: str, turn_id: str, after_seq: int) -> list[tuple]:
    """``(data,)`` of the session's ``share`` events in the turn after ``after_seq``."""
    return conn.execute("SELECT data FROM events WHERE type = 'share' AND session_id = ? AND turn_id = ? "
                        "AND seq > ? ORDER BY seq", (session_id, turn_id, after_seq)).fetchall()


def turn_shared(conn: sqlite3.Connection | Writes, turn_id: str) -> tuple | None:
    return conn.execute("SELECT 1 FROM events WHERE type = 'share' AND turn_id = ? LIMIT 1",
                        (turn_id,)).fetchone()


def result_found(conn: sqlite3.Connection | Writes, session_id: str, result_id: str) -> tuple | None:
    """``(found,)`` as the ``submit_result`` call that made the result said it."""
    return conn.execute("SELECT json_extract(data, '$.found') FROM events WHERE session_id = ? AND type = 'comms.call' "
                        "AND json_extract(data, '$.result_id') = ? ORDER BY seq DESC LIMIT 1",
                        (session_id, result_id)).fetchone()


def continuations(conn: sqlite3.Connection | Writes, chat_id: str) -> sqlite3.Cursor:
    """``(from, to)`` of each thread of the chat whose work continued in another, oldest first."""
    return conn.execute("SELECT json_extract(data, '$.from'), json_extract(data, '$.to') FROM events "
                        "WHERE type = 'thread.continued' AND chat_id = ? ORDER BY seq", (chat_id,))


def origins_of_type(conn: sqlite3.Connection | Writes, event_type: str) -> list[tuple]:
    """``(session_id, chat_id, thread_ts, epoch, turn_id)`` of every event of the type."""
    return conn.execute(
        "SELECT session_id, chat_id, thread_ts, epoch, turn_id FROM events WHERE type = ?",
        (event_type,)).fetchall()


def last_event_seq(conn: sqlite3.Connection | Writes) -> tuple:
    return conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()


def _event_types(types: Iterable[str] | None, left_out: Iterable[str],
                 left_out_prefixes: Iterable[str]) -> tuple[str, dict[str, Any]]:
    """The SQL that keeps ``types``, or all but the left out ones when None, and its parameters."""
    if types is not None:
        names = sorted(types)
        return (f"type IN ({', '.join(f':t{i}' for i in range(len(names)))})",
                {f"t{i}": n for i, n in enumerate(names)})
    left = sorted(left_out)
    clause = " AND ".join([f"type NOT LIKE '{p}%'" for p in left_out_prefixes]
                          + [f"type NOT IN ({', '.join(f':t{i}' for i in range(len(left)))})"])
    return clause, {f"t{i}": n for i, n in enumerate(left)}


def thread_events(conn: sqlite3.Connection | Writes, chat_id: str, *, thread: str | None, after_seq: int,
                  since: str | None, limit: int, types: Iterable[str] | None, left_out: Iterable[str],
                  left_out_prefixes: Iterable[str]) -> list[tuple]:
    """The events of the chat's shown threads, or of one ``thread``, oldest first (``EVENT_COLUMNS``)."""
    clause, params = _event_types(types, left_out, left_out_prefixes)
    return conn.execute(
        f"SELECT {EVENT_COLUMNS} FROM events e WHERE chat_id = :chat AND thread_ts IS NOT NULL "
        "AND (:thread IS NULL OR thread_ts = :thread) AND seq > :after AND (:since IS NULL OR ts >= :since) "
        f"AND {in_shown_thread('e')} AND {clause} ORDER BY seq LIMIT :limit",
        {"chat": chat_id, "thread": thread, "after": after_seq, "since": since, "limit": limit, **params}
    ).fetchall()


def role_and_place(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """Its role, chat and thread."""
    return conn.execute("SELECT role, chat_id, thread_ts FROM sessions WHERE id = ?", (session_id,)).fetchone()


def role_of(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute("SELECT role FROM sessions WHERE id = ?", (session_id,)).fetchone()


def place_of(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """Its chat and thread."""
    return conn.execute("SELECT chat_id, thread_ts FROM sessions WHERE id = ?", (session_id,)).fetchone()


# ── sessions ─────────────────────────────────────────────────────────────────

def session_to_retire(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """Its incarnation, status, epoch and when it was retired."""
    return conn.execute("SELECT incarnation, status, epoch, retired_at FROM sessions WHERE id = ?",
                        (session_id,)).fetchone()


def retire_session(conn: sqlite3.Connection | Writes, session_id: str, *, status: str, why: str, now: str) -> None:
    conn.execute("UPDATE sessions SET status = ?, retired_at = ?, retired_reason = ?, updated_at = ? WHERE id = ?",
                 (status, now, why, now, session_id))


def set_predecessor(conn: sqlite3.Connection | Writes, session_id: str, *, incarnation: int, predecessor: str) -> None:
    conn.execute("UPDATE sessions SET incarnation = ?, predecessor = ? WHERE id = ?",
                 (incarnation, predecessor, session_id))


def session_lineage(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """Its predecessor, chat and role."""
    return conn.execute("SELECT predecessor, chat_id, role FROM sessions WHERE id = ?",
                        (session_id,)).fetchone()


def retired_reason(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute("SELECT retired_reason FROM sessions WHERE id = ?", (session_id,)).fetchone()


def sessions_of_role(conn: sqlite3.Connection | Writes, chat_id: str, role: str) -> sqlite3.Cursor:
    """The ids of every session the role had in the chat, the retired ones too."""
    return conn.execute("SELECT id FROM sessions WHERE chat_id = ? AND role = ?", (chat_id, role))


def live_coordinator_of_any_role(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    return conn.execute(
        "SELECT id FROM sessions WHERE chat_id = ? AND role LIKE '%-coordinator' "
        "AND retired_at IS NULL LIMIT 1", (chat_id,)).fetchone()


def session_for_input(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """Its role, chat, thread, whether it is retired, and its status."""
    return conn.execute("SELECT role, chat_id, thread_ts, retired_at IS NOT NULL, status FROM sessions WHERE id = ?",
                        (session_id,)).fetchone()


def unjudged_sessions(conn: sqlite3.Connection | Writes, roles: Sequence[str]) -> sqlite3.Cursor:
    """The live sessions of ``roles`` with a turn finished after their last ``input.ended`` and no wake to run."""
    marks = ", ".join("?" * len(roles))
    return conn.execute(
        f"SELECT s.id FROM sessions s WHERE s.retired_at IS NULL AND s.role IN ({marks}) AND EXISTS ("
        "SELECT 1 FROM events f WHERE f.session_id = s.id AND f.type = 'turn.finished' AND f.seq > coalesce(("
        "SELECT json_extract(i.data, '$.through') FROM events i WHERE i.session_id = s.id "
        "AND i.type = 'input.ended' ORDER BY i.seq DESC LIMIT 1), 0)) AND NOT EXISTS ("
        "SELECT 1 FROM wakes k WHERE k.session_id = s.id AND k.state IN ('queued', 'taken'))", roles)


def pool_of_session(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """The state of the account it runs on, and when its limit resets."""
    return conn.execute("SELECT p.state, p.resets_at FROM pools p JOIN sessions s ON s.pool = p.id WHERE s.id = ?",
                        (session_id,)).fetchone()


# ── turns and runs ───────────────────────────────────────────────────────────

_MEASURED = "usage IS NOT NULL AND json_extract(usage, '$.context_tokens') IS NOT NULL"


def measured_usage(conn: sqlite3.Connection | Writes, session_id: str, *, first: bool = False,
                   before: int | None = None) -> tuple | None:
    """The usage of the session's first or latest turn that recorded its context's size (of those before
    the turn at rowid ``before``)."""
    sql, params = f"SELECT usage FROM turns WHERE session_id = ? AND {_MEASURED}", [session_id]
    if before is not None:
        sql, params = sql + " AND rowid < ?", [*params, before]
    return conn.execute(f"{sql} ORDER BY rowid {'ASC' if first else 'DESC'} LIMIT 1", params).fetchone()


def latest_input_turn(conn: sqlite3.Connection | Writes, session_id: str) -> tuple:
    """The rowid of its latest turn that its CLI didn't start itself."""
    return conn.execute("SELECT max(rowid) FROM turns WHERE session_id = ? AND origin <> 'injected'",
                        (session_id,)).fetchone()


def running_turn_in_chat(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    return conn.execute("SELECT 1 FROM turns t JOIN sessions s ON s.id = t.session_id WHERE s.chat_id = ? "
                        "AND t.status = 'running' LIMIT 1", (chat_id,)).fetchone()


def live_background_run(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute(
        "SELECT 1 FROM runs WHERE session_id = ? AND background = 1 AND state IN ('running', 'waiting') LIMIT 1",
        (session_id,)).fetchone()


# ── wakes and timers ─────────────────────────────────────────────────────────

def taken_wake(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute("SELECT 1 FROM wakes WHERE session_id = ? AND state = 'taken' LIMIT 1",
                        (session_id,)).fetchone()


def unfinished_wake_in_chat(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    """Whether a wake of a live session of the chat is queued or taken."""
    return conn.execute("SELECT 1 FROM wakes k JOIN sessions s ON s.id = k.session_id WHERE s.chat_id = ? "
                        "AND s.retired_at IS NULL AND k.state IN ('queued', 'taken') LIMIT 1", (chat_id,)).fetchone()


def wake_state_and_turn(conn: sqlite3.Connection | Writes, wake_id: str) -> tuple | None:
    return conn.execute("SELECT state, turn_id FROM wakes WHERE id = ?", (wake_id,)).fetchone()


def wakes_of_turns(conn: sqlite3.Connection | Writes, turn_ids: Sequence[str]) -> list[tuple]:
    """The id and reason of every wake the turns took."""
    marks = ", ".join("?" * len(turn_ids))
    return conn.execute(f"SELECT id, reason FROM wakes WHERE turn_id IN ({marks})", turn_ids).fetchall()


def hop_wakes_of_turns(conn: sqlite3.Connection | Writes, turn_ids: Sequence[str]) -> sqlite3.Cursor:
    """The ids of the wakes the turns took that carried a hop (``deleg:<hop>``)."""
    return conn.execute(
        f"SELECT id FROM wakes WHERE turn_id IN ({', '.join('?' * len(turn_ids))}) AND id LIKE 'deleg:%'",
        turn_ids)


def armed_wake_timer(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple | None:
    """Whether a timer of the chat is armed that wakes someone (not a job's)."""
    return conn.execute("SELECT 1 FROM timers WHERE chat_id = ? AND state = 'armed' AND job IS NULL LIMIT 1",
                        (chat_id,)).fetchone()


# ── goals ────────────────────────────────────────────────────────────────────

def goals_not_in(conn: sqlite3.Connection | Writes, states: Sequence[str]) -> list[tuple]:
    """The id, chat and end time of every goal in none of ``states``."""
    marks = ", ".join("?" * len(states))
    return conn.execute(
        f"SELECT id, chat_id, ends_at FROM goals WHERE state NOT IN ({marks})", states).fetchall()


# ── events ───────────────────────────────────────────────────────────────────

def newest_event(conn: sqlite3.Connection | Writes) -> tuple:
    return conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()


def last_finished_turn_event(conn: sqlite3.Connection | Writes, session_id: str) -> tuple:
    return conn.execute("SELECT max(seq) FROM events WHERE session_id = ? AND type = 'turn.finished'",
                        (session_id,)).fetchone()


def last_input_through(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """The event the session's last ``input.ended`` judged up to."""
    return conn.execute("SELECT json_extract(data, '$.through') FROM events WHERE session_id = ? "
                        "AND type = 'input.ended' ORDER BY seq DESC LIMIT 1", (session_id,)).fetchone()


def last_input_turns(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    """The turns of the session's last ``input.ended``, and whether they answered it."""
    return conn.execute("SELECT json_extract(data, '$.turns'), json_extract(data, '$.answered') FROM events "
                        "WHERE session_id = ? AND type = 'input.ended' ORDER BY seq DESC LIMIT 1",
                        (session_id,)).fetchone()


def input_ended_with_turn(conn: sqlite3.Connection | Writes, turn_id: str) -> tuple | None:
    return conn.execute(
        "SELECT 1 FROM events e, json_each(e.data, '$.turns') t WHERE e.type = 'input.ended' "
        "AND t.value = ? LIMIT 1", (turn_id,)).fetchone()


def finished_turns_between(conn: sqlite3.Connection | Writes, session_id: str, since: int,
                           through: int) -> sqlite3.Cursor:
    """Each ``turn.finished``: its seq, turn, status, error and the wakes that went back to the queue."""
    return conn.execute(
        "SELECT seq, turn_id, json_extract(data, '$.status'), json_extract(data, '$.error'), "
        "json_extract(data, '$.wakes_requeued') FROM events WHERE session_id = ? AND type = 'turn.finished' "
        "AND seq > ? AND seq <= ? ORDER BY seq", (session_id, since, through))


def turns_stopped_by(conn: sqlite3.Connection | Writes, session_id: str, turn_ids: Sequence[str],
                     by: str) -> sqlite3.Cursor:
    marks = ", ".join("?" * len(turn_ids))
    return conn.execute(
        f"SELECT turn_id FROM events WHERE session_id = ? AND type = 'turn.stopped' AND turn_id IN ({marks}) "
        "AND json_extract(data, '$.by') = ?", (session_id, *turn_ids, by))


def first_turn_started(conn: sqlite3.Connection | Writes, session_id: str, turn_ids: Sequence[str]) -> tuple:
    """The seq at which the first of the turns started."""
    marks = ", ".join("?" * len(turn_ids))
    return conn.execute("SELECT min(seq) FROM events WHERE session_id = ? AND type = 'turn.started' "
                        f"AND turn_id IN ({marks})", (session_id, *turn_ids)).fetchone()


def stop_between(conn: sqlite3.Connection | Writes, session_id: str, since: int, through: int) -> tuple | None:
    """Whether the session was stopped in that span of events."""
    return conn.execute("SELECT 1 FROM events WHERE session_id = ? AND type = 'session' AND "
                        "json_extract(data, '$.reason') = 'stop' AND seq > ? AND seq <= ? LIMIT 1",
                        (session_id, since, through)).fetchone()


def comms_calls_of_turns(conn: sqlite3.Connection | Writes, session_id: str,
                         turn_ids: Sequence[str]) -> sqlite3.Cursor:
    marks = ", ".join("?" * len(turn_ids))
    return conn.execute(
        f"SELECT data FROM events WHERE session_id = ? AND type = 'comms.call' AND turn_id IN ({marks}) ORDER BY seq",
        (session_id, *turn_ids))


def latest_tool_steps(conn: sqlite3.Connection | Writes, session_id: str, limit: int) -> list[tuple]:
    """The title and target of the session's latest tool steps, the newest first."""
    return conn.execute("SELECT json_extract(data, '$.title'), json_extract(data, '$.target') FROM events "
                        "WHERE session_id = ? AND type = 'step.tool' ORDER BY seq DESC LIMIT ?",
                        (session_id, limit)).fetchall()


def latest_session_event(conn: sqlite3.Connection | Writes, session_id: str, event_type: str) -> tuple | None:
    """The data and time of the session's latest event of that type."""
    return conn.execute("SELECT data, ts FROM events WHERE session_id = ? AND type = ? ORDER BY seq DESC LIMIT 1",
                        (session_id, event_type)).fetchone()


def thread_continued_to(conn: sqlite3.Connection | Writes, event_type: str, chat_id: str, ts: str) -> tuple | None:
    """Where the thread's latest event of that type says it went."""
    return conn.execute("SELECT json_extract(data, '$.to') FROM events WHERE type = ? AND chat_id = ? AND "
                        "thread_ts = ? ORDER BY seq DESC LIMIT 1", (event_type, chat_id, ts)).fetchone()


def goal_progress(conn: sqlite3.Connection | Writes, chat_id: str) -> tuple:
    """The chat's latest event that can make another attempt at a goal useful."""
    return conn.execute(
        "SELECT coalesce(max(seq), 0) FROM events WHERE chat_id = ? AND ("
        "type IN ('task', 'task.report', 'result') OR "
        "(type = 'timer' AND json_extract(data, '$.action') IN ('arm', 'redefine')) OR "
        "(type = 'message' AND json_extract(data, '$.author_kind') = 'owner'))", (chat_id,)).fetchone()


def latest_keeper_wake(conn: sqlite3.Connection | Writes, chat_id: str, goal_id: str) -> tuple | None:
    return conn.execute("SELECT data FROM events WHERE type = 'keeper.wake' AND chat_id = ? "
                        "AND json_extract(data, '$.goal_id') = ? ORDER BY seq DESC LIMIT 1",
                        (chat_id, goal_id)).fetchone()
