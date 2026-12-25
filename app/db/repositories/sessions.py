"""SQL on sessions, their processes and their queue.

The tables: ``sessions``, ``procs``, ``wakes``, ``pools``, ``grants`` and ``comms_tokens``.

Each function runs one statement on the connection it is given: the open
one, or the transaction of the caller (``Tx``, ``Writes``), which executes
the same way. Opening transactions, and what a row means, is the caller's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Collection, Iterable, Sequence

if TYPE_CHECKING:
    import sqlite3


def token_owner(conn: sqlite3.Connection, token_sha256: str) -> tuple | None:
    """A comms token's epoch, and its session: epoch, retired_at, id, role, agent, chat_id, thread_ts, cwd."""
    return conn.execute(
        "SELECT t.epoch, s.epoch, s.retired_at, s.id, s.role, s.agent, s.chat_id, s.thread_ts, "
        "json_extract(s.spec, '$.cwd') FROM comms_tokens t JOIN sessions s ON s.id = t.session_id "
        "WHERE t.sha256 = ?", (token_sha256,)).fetchone()


def caller_row(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """A session as the comms tools see it: (id, role, epoch, agent, chat_id, thread_ts, cwd)."""
    return conn.execute(
        "SELECT id, role, epoch, agent, chat_id, thread_ts, json_extract(spec, '$.cwd') FROM sessions WHERE id = ?",
        (session_id,)).fetchone()


def epoch_of(conn: sqlite3.Connection, session_id: str) -> int:
    """The epoch of a session that exists."""
    return conn.execute("SELECT epoch FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]


def spec_model(conn: sqlite3.Connection, session_id: str) -> str | None:
    """The model in the spec of a session that exists."""
    return conn.execute("SELECT json_extract(spec, '$.model') FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]


def agent_row(conn: sqlite3.Connection, session_id: str | None) -> tuple | None:
    """A session's agent, as a row: (agent,)."""
    return conn.execute("SELECT agent FROM sessions WHERE id = ?", (session_id,)).fetchone()


def pool_of(conn: sqlite3.Connection, session_id: str) -> str | None:
    """The pool of a session that exists."""
    return conn.execute("SELECT pool FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]


def paused_and_status(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """A session's (paused, status)."""
    return conn.execute("SELECT paused, status FROM sessions WHERE id = ?", (session_id,)).fetchone()


def preset_and_project_pid(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """A session's preset and its chat's project pid (None outside a project)."""
    return conn.execute(
        "SELECT s.preset, c.project_pid FROM sessions s LEFT JOIN chats c ON c.id = s.chat_id WHERE s.id = ?",
        (session_id,)).fetchone()


def unretired_row(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """A row when the session exists and isn't retired."""
    return conn.execute("SELECT 1 FROM sessions WHERE id = ? AND retired_at IS NULL", (session_id,)).fetchone()


def latest_process_of_epoch(conn: sqlite3.Connection, session_id: str, epoch: int) -> tuple | None:
    """The (pid, start_ticks) of the latest process of a session's epoch."""
    return conn.execute(
        "SELECT pid, start_ticks FROM procs WHERE session_id = ? AND epoch = ? ORDER BY started_at DESC LIMIT 1",
        (session_id, epoch)).fetchone()


def wake_delivery(conn: sqlite3.Connection, wake_id: str) -> tuple | None:
    """A wake's (session_id, delivery)."""
    return conn.execute("SELECT session_id, json_extract(meta, '$.delivery') FROM wakes WHERE id = ?",
                        (wake_id,)).fetchone()


def pool_state_row(conn: sqlite3.Connection, pool_id: str) -> tuple | None:
    """A pool's state, as a row: (state,)."""
    return conn.execute("SELECT state FROM pools WHERE id = ?", (pool_id,)).fetchone()


#: The columns of a session's view row, in order.
SESSION_COLUMNS = ("id, seq, chat_id, thread_ts, role, preset, agent, pool, spec, native_id, status, epoch, "
                   "recycle_pending, paused, retired_at, created_at, updated_at")
#: Open parked review items, per session: the session waits for the
#: decision (ch 07 §2, §6), except for a new message from the person.
DECISION_HOLDS = ("SELECT session_id, group_concat(id, ' '), min(expires_at) FROM review_items "
                  "WHERE state = 'open' AND parked = 1 AND session_id IS NOT NULL "
                  "AND (expires_at IS NULL OR expires_at > ?) GROUP BY session_id")
#: A person's new message (not one handed back): they are here.
NEW_PERSON_MESSAGE = ("id LIKE 'msg:%' AND json_extract(meta, '$.origin') = 'person' "
                      "AND coalesce(json_extract(meta, '$.handed_back'), 0) = 0")


def insert_session(conn: sqlite3.Connection, *, session_id: str, seq: int, chat_id: str | None,
                   thread_ts: str | None, role: str, preset: str | None, agent: str, pool: str, spec: str,
                   report: str, requires: str, now: str) -> None:
    """Add a cold session at epoch 0; ``spec``, ``report`` and ``requires`` are JSON text."""
    conn.execute("INSERT INTO sessions (id, seq, chat_id, thread_ts, role, preset, agent, pool, spec, report, "
                 "requires, status, epoch, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, json(?), "
                 "json(?), json(?), 'cold', 0, ?, ?)",
                 (session_id, seq, chat_id, thread_ts, role, preset, agent, pool, spec, report, requires, now, now))


def list_session_rows(conn: sqlite3.Connection, *, chat: str | None, thread: str | None, role: str | None,
                      state: str | None, after_seq: int, before_seq: int | None, limit: int,
                      backwards: bool) -> list[tuple]:
    """The view rows that match, by seq: the oldest first, or the newest first with ``backwards``."""
    return conn.execute(
        f"SELECT {SESSION_COLUMNS} FROM sessions WHERE (:chat IS NULL OR chat_id = :chat) "
        "AND (:thread IS NULL OR thread_ts = :thread) AND (:role IS NULL OR role = :role) "
        "AND (:state IS NULL OR status = :state) AND seq > :after AND (:before IS NULL OR seq < :before) "
        f"ORDER BY seq {'DESC' if backwards else 'ASC'} LIMIT :limit",
        {"chat": chat, "thread": thread, "role": role, "state": state, "after": after_seq,
         "before": before_seq, "limit": limit}).fetchall()


def session_rows(conn: sqlite3.Connection, session_ids: Sequence[str]) -> list[tuple]:
    """The view rows of these sessions, in no set order."""
    marks = ", ".join("?" * len(session_ids))
    return conn.execute(f"SELECT {SESSION_COLUMNS} FROM sessions WHERE id IN ({marks})", session_ids).fetchall()


def session_row(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """One session's view row."""
    return conn.execute(f"SELECT {SESSION_COLUMNS} FROM sessions WHERE id = ?", (session_id,)).fetchone()


def session_metas(conn: sqlite3.Connection, session_ids: Sequence[str]) -> list[tuple]:
    """What never changes for each session: id, agent, role, preset, chat, thread, its chat's project, folder."""
    marks = ", ".join("?" * len(session_ids))
    return conn.execute(
        "SELECT s.id, s.agent, s.role, s.preset, s.chat_id, s.thread_ts, ch.project_pid, "
        "json_extract(s.spec, '$.cwd') FROM sessions s LEFT JOIN chats ch ON ch.id = s.chat_id "
        f"WHERE s.id IN ({marks})", session_ids).fetchall()


def status_and_epoch(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """A session's ``(status, epoch)``."""
    return conn.execute("SELECT status, epoch FROM sessions WHERE id = ?", (session_id,)).fetchone()


def is_retired(conn: sqlite3.Connection, session_id: str) -> int:
    """1 if the session (one that exists) was retired, else 0."""
    return conn.execute("SELECT retired_at IS NOT NULL FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]


def session_retired_at(conn: sqlite3.Connection, session_id: str) -> str | None:
    """When a session that exists was retired; None if it wasn't."""
    return conn.execute("SELECT retired_at FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]


def status_and_retired_at(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """A session's ``(status, retired_at)``."""
    return conn.execute("SELECT status, retired_at FROM sessions WHERE id = ?", (session_id,)).fetchone()


def spec_and_requires(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """A session's ``(spec, requires)``, as JSON text."""
    return conn.execute("SELECT spec, requires FROM sessions WHERE id = ?", (session_id,)).fetchone()


def attach_facts(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """What starting a session's process needs: ``(spec, requires, native_id, epoch)``."""
    return conn.execute("SELECT spec, requires, native_id, epoch FROM sessions WHERE id = ?",
                        (session_id,)).fetchone()


def runs_lost_untold(conn: sqlite3.Connection, session_id: str) -> int:
    """How many lost sub-agents the session (one that exists) hasn't been told of."""
    return conn.execute("SELECT runs_lost_untold FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]


def native_sessions(conn: sqlite3.Connection, session_ids: Sequence[str]) -> list[tuple]:
    """``(id, native_id, epoch)`` of those of these sessions whose CLI has one, by id."""
    marks = ", ".join("?" * len(session_ids))
    return conn.execute(
        f"SELECT id, native_id, epoch FROM sessions WHERE id IN ({marks}) AND native_id IS NOT NULL ORDER BY id",
        tuple(session_ids)).fetchall()


def paused_sessions(conn: sqlite3.Connection) -> list[tuple]:
    """``(id, why)`` of every paused session."""
    return conn.execute("SELECT id, paused FROM sessions WHERE paused IS NOT NULL").fetchall()


def session_counts_by_status(conn: sqlite3.Connection) -> list[tuple]:
    """``(status, count)`` over the sessions that aren't retired."""
    return conn.execute("SELECT status, count(*) FROM sessions WHERE retired_at IS NULL "
                        "GROUP BY status").fetchall()


def count_released(conn: sqlite3.Connection) -> int:
    """How many live sessions are cold but have a CLI conversation to resume."""
    return conn.execute("SELECT count(*) FROM sessions WHERE retired_at IS NULL AND "
                        "status = 'cold' AND native_id IS NOT NULL").fetchone()[0]


def set_spec(conn: sqlite3.Connection, session_id: str, spec: str, now: str) -> None:
    """Replace a session's spec (JSON text)."""
    conn.execute("UPDATE sessions SET spec = json(?), updated_at = ? WHERE id = ?", (spec, now, session_id))


def set_paused(conn: sqlite3.Connection, session_id: str, reason: str | None, now: str) -> None:
    """Pause a session for ``reason``, or lift its pause with None."""
    conn.execute("UPDATE sessions SET paused = ?, updated_at = ? WHERE id = ?", (reason, now, session_id))


def mark_recycle_pending(conn: sqlite3.Connection, session_ids: Sequence[str], now: str) -> None:
    """Mark these sessions' processes to be replaced at their next idle boundary."""
    conn.executemany("UPDATE sessions SET recycle_pending = 1, updated_at = ? WHERE id = ?",
                     [(now, s) for s in session_ids])


def next_epoch(conn: sqlite3.Connection, session_id: str) -> int:
    """Start a session's next epoch; returns it."""
    return conn.execute("UPDATE sessions SET epoch = epoch + 1 WHERE id = ? RETURNING epoch",
                        (session_id,)).fetchone()[0]


def set_cold_next_epoch(conn: sqlite3.Connection, session_id: str, now: str) -> int:
    """Make a session cold and start its next epoch; returns it."""
    return conn.execute("UPDATE sessions SET status = 'cold', epoch = epoch + 1, updated_at = ? "
                        "WHERE id = ? RETURNING epoch", (now, session_id)).fetchone()[0]


def set_attached(conn: sqlite3.Connection, session_id: str, *, native_id: str | None, report: str,
                 pool: str) -> None:
    """Record what a session's new process reported (``report`` is JSON text)."""
    conn.execute("UPDATE sessions SET native_id = ?, report = json(?), recycle_pending = 0, pool = ? WHERE id = ?",
                 (native_id, report, pool, session_id))


def lower_runs_lost_untold(conn: sqlite3.Connection, session_id: str, told: int) -> None:
    """The session was told of ``told`` of its lost sub-agents."""
    conn.execute("UPDATE sessions SET runs_lost_untold = max(0, runs_lost_untold - ?) WHERE id = ?",
                 (told, session_id))


def sessions_with_procs(conn: sqlite3.Connection) -> list[tuple]:
    """``(session_id,)`` of every session with a registered process."""
    return conn.execute("SELECT DISTINCT session_id FROM procs WHERE session_id IS NOT NULL").fetchall()


def session_procs(conn: sqlite3.Connection, session_id: str) -> list[tuple]:
    """``(pid, start_ticks)`` of a session's registered processes."""
    return conn.execute("SELECT pid, start_ticks FROM procs WHERE session_id = ?", (session_id,)).fetchall()


def register_proc(conn: sqlite3.Connection, row: tuple) -> None:
    """Register a process; ``row`` has every column of ``procs``, in order."""
    conn.execute("INSERT OR REPLACE INTO procs VALUES (?, ?, ?, ?, ?, ?)", row)


def delete_proc(conn: sqlite3.Connection, key: tuple[int, int]) -> None:
    """Forget one process, by its ``(pid, start_ticks)``."""
    conn.execute("DELETE FROM procs WHERE pid = ? AND start_ticks = ?", key)


def delete_session_procs(conn: sqlite3.Connection, session_id: str) -> None:
    """Forget every process of a session."""
    conn.execute("DELETE FROM procs WHERE session_id = ?", (session_id,))


def stranded_sessions(conn: sqlite3.Connection) -> list[tuple]:
    """``(session_id,)`` of every retired session that still has queued wakes, by id."""
    return conn.execute(
        "SELECT DISTINCT w.session_id FROM wakes w JOIN sessions s ON s.id = w.session_id "
        "WHERE w.state = 'queued' AND s.retired_at IS NOT NULL ORDER BY w.session_id").fetchall()


def queue_counts(conn: sqlite3.Connection) -> list[tuple]:
    """``(pool, priority, count)`` of the queued wakes."""
    return conn.execute("SELECT s.pool, w.priority, count(*) FROM wakes w JOIN sessions s ON "
                        "s.id = w.session_id WHERE w.state = 'queued' GROUP BY s.pool, w.priority"
                        ).fetchall()


def admission_candidates(conn: sqlite3.Connection) -> list[tuple]:
    """Per live session and priority with queued wakes: the oldest's time, and whether any is ``now`` or ``add``."""
    return conn.execute(
        "SELECT w.session_id, w.priority, min(w.created_at), "
        "max(coalesce(json_extract(w.meta, '$.delivery') = 'now', 0)), "
        "max(coalesce(json_extract(w.meta, '$.delivery') = 'add', 0)) "
        "FROM wakes w JOIN sessions s ON s.id = w.session_id WHERE w.state = 'queued' "
        "AND s.retired_at IS NULL GROUP BY w.session_id, w.priority").fetchall()


def sessions_with_new_person_message(conn: sqlite3.Connection) -> sqlite3.Cursor:
    """``(session_id,)`` of every session with a queued new message from the person."""
    return conn.execute(
        f"SELECT DISTINCT session_id FROM wakes WHERE state = 'queued' AND {NEW_PERSON_MESSAGE}")


def queued_wakes(conn: sqlite3.Connection, session_id: str) -> list[tuple]:
    """``(id, envelope, meta, created_at, reason)`` of a session's queued wakes, in the order they came."""
    return conn.execute(
        "SELECT id, envelope, meta, created_at, reason FROM wakes WHERE session_id = ? AND state = 'queued' "
        "ORDER BY rowid", (session_id,)).fetchall()


def has_queued_wake(conn: sqlite3.Connection, session_id: str) -> bool:
    """Whether a session has a queued wake."""
    return conn.execute("SELECT 1 FROM wakes WHERE session_id = ? AND state = 'queued' LIMIT 1",
                        (session_id,)).fetchone() is not None


def queued_now_wakes(conn: sqlite3.Connection, session_id: str) -> list[tuple]:
    """``(id, confirmed_runs)`` of a session's queued "send now" wakes."""
    return conn.execute(
        "SELECT id, json_extract(meta, '$.confirmed_runs') FROM wakes WHERE session_id = ? "
        "AND state = 'queued' AND json_extract(meta, '$.delivery') = 'now'", (session_id,)).fetchall()


def make_wake_add(conn: sqlite3.Connection, wake_id: str) -> list[tuple]:
    """Let a queued wake join the running turn; ``[(id,)]``, or empty if it is no longer queued."""
    return conn.execute(
        "UPDATE wakes SET meta = json_set(meta, '$.delivery', 'add') WHERE id = ? AND state = 'queued' "
        "RETURNING id", (wake_id,)).fetchall()


def drop_queued_wakes(conn: sqlite3.Connection, wake_ids: Sequence[str], now: str) -> None:
    """Drop those of these wakes that are still queued."""
    conn.executemany("UPDATE wakes SET state = 'dropped', done_at = ? WHERE id = ? AND "
                     "state = 'queued'", [(now, wid) for wid in wake_ids])


def pool_rows(conn: sqlite3.Connection) -> list[tuple]:
    """``(id, state, resets_at)`` of every pool."""
    return conn.execute("SELECT id, state, resets_at FROM pools").fetchall()


def save_pool(conn: sqlite3.Connection, pool_id: str, state: str, resets_at: str | None, now: str) -> None:
    """Write a pool's row, new or not."""
    conn.execute("INSERT INTO pools (id, state, resets_at, updated_at) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT (id) DO UPDATE SET state = excluded.state, "
                 "resets_at = excluded.resets_at, updated_at = excluded.updated_at",
                 (pool_id, state, resets_at, now))


def insert_grant(conn: sqlite3.Connection, *, grant_id: str, session_id: str, tool: str | None,
                 input_sha256: str | None, now: str, expires_at: str) -> None:
    """Add a grant: one call the person allowed after its process was gone."""
    conn.execute("INSERT INTO grants (id, session_id, tool, input_sha256, created_at, expires_at) "
                 "VALUES (?, ?, ?, ?, ?, ?)", (grant_id, session_id, tool, input_sha256, now, expires_at))


def usable_grants(conn: sqlite3.Connection, session_id: str, now: str) -> list[tuple]:
    """``(id, session_id, tool, input_sha256, expires_at)`` of a session's unspent, unexpired grants."""
    return conn.execute("SELECT id, session_id, tool, input_sha256, expires_at FROM grants "
                        "WHERE session_id = ? AND used_at IS NULL AND expires_at > ?",
                        (session_id, now)).fetchall()


def spend_grant(conn: sqlite3.Connection, grant_id: str, now: str) -> int:
    """Spend a grant; the rows changed: 0 if it was spent already."""
    return conn.execute("UPDATE grants SET used_at = ? WHERE id = ? AND used_at IS NULL",
                        (now, grant_id)).rowcount


def count_rule_uses(conn: sqlite3.Connection, rule_ids: Sequence[str]) -> None:
    """Count one more use of each of these rules."""
    conn.executemany("UPDATE rules SET uses = uses + 1 WHERE id = ?", [(r,) for r in rule_ids])


def delete_comms_tokens_before(conn: sqlite3.Connection, session_id: str, epoch: int) -> None:
    """Forget a session's comms tokens of the epochs before ``epoch``."""
    conn.execute("DELETE FROM comms_tokens WHERE session_id = ? AND epoch < ?", (session_id, epoch))


def insert_comms_token(conn: sqlite3.Connection, *, sha256: str, session_id: str, epoch: int, now: str) -> None:
    """Add a session's comms token (its digest) for one epoch."""
    conn.execute("INSERT INTO comms_tokens (sha256, session_id, epoch, created_at) VALUES (?, ?, ?, ?)",
                 (sha256, session_id, epoch, now))


def answers_by_subject(conn: sqlite3.Connection, prefix: str) -> list[tuple]:
    """``(subject, answer)`` of the review items whose subject starts with ``prefix``: ``open``, or the decision."""
    return conn.execute("SELECT subject, CASE state WHEN 'open' THEN 'open' ELSE "
                        "json_extract(decision, '$.decision') END FROM review_items WHERE subject "
                        "LIKE ? AND state IN ('open', 'decided')", (f"{prefix}%",)).fetchall()


def decision_holds(conn: sqlite3.Connection, now: str) -> sqlite3.Cursor:
    """``(session_id, item ids joined by a space, earliest expiry)`` of each session's open parked items."""
    return conn.execute(DECISION_HOLDS, (now,))


def open_items_among(conn: sqlite3.Connection, item_ids: Collection[str], now: str) -> sqlite3.Cursor:
    """``(id, expires_at)`` of those of these review items still open and not expired."""
    marks = ", ".join("?" * len(item_ids))
    return conn.execute(
        f"SELECT id, expires_at FROM review_items WHERE id IN ({marks}) AND state = 'open' "
        "AND (expires_at IS NULL OR expires_at > ?)", (*item_ids, now))


def open_review_counts(conn: sqlite3.Connection) -> tuple:
    """How many review items are open, and how many of those are parked."""
    return conn.execute("SELECT count(*), coalesce(sum(parked), 0) FROM review_items "
                        "WHERE state = 'open'").fetchone()


def open_native_items(conn: sqlite3.Connection, session_id: str) -> list[tuple]:
    """``(id,)`` of a session's open items whose call its CLI holds."""
    return conn.execute("SELECT id FROM review_items WHERE session_id = ? AND state = 'open' "
                        "AND parked = 0 AND native IS NOT NULL", (session_id,)).fetchall()


def has_open_parked_item(conn: sqlite3.Connection, session_id: str) -> bool:
    """Whether a session has an open parked review item."""
    return conn.execute("SELECT 1 FROM review_items WHERE session_id = ? AND state = 'open' AND parked = 1 LIMIT 1",
                        (session_id,)).fetchone() is not None


def is_item_open(conn: sqlite3.Connection, item_id: str) -> bool:
    """Whether a review item is open."""
    return conn.execute("SELECT 1 FROM review_items WHERE id = ? AND state = 'open'",
                        (item_id,)).fetchone() is not None


def item_session(conn: sqlite3.Connection, item_id: str) -> tuple | None:
    """``(session_id,)`` of a review item."""
    return conn.execute("SELECT session_id FROM review_items WHERE id = ?", (item_id,)).fetchone()


def open_items_on(conn: sqlite3.Connection, subject: str) -> list[tuple]:
    """``(id,)`` of the open review items on a subject."""
    return conn.execute("SELECT id FROM review_items WHERE subject = ? AND state = 'open'",
                        (subject,)).fetchall()


def session_spec(conn: sqlite3.Connection, session_id: str | None) -> tuple | None:
    """A session's ``(spec,)`` JSON."""
    return conn.execute("SELECT spec FROM sessions WHERE id = ?", (session_id,)).fetchone()


def session_has_proc(conn: sqlite3.Connection, session_id: str) -> bool:
    """Whether a process is registered for the session."""
    return conn.execute(
        "SELECT 1 FROM procs WHERE session_id = ? LIMIT 1", (session_id,)).fetchone() is not None

#: The sessions of each scope that takes a ``run`` intent (``retired_at`` is checked apart).
IN_SCOPE = {"space": "1 = 1", "chat": "chat_id = :id", "coordinator": "chat_id = :id AND role LIKE '%coordinator'",
            "thread": "chat_id = :chat AND thread_ts = :ts", "session": "id = :id"}


def epoch_row(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """The session's epoch, as a one-column row; None when there is no such session."""
    return conn.execute("SELECT epoch FROM sessions WHERE id = ?", (session_id,)).fetchone()


def set_status(conn: sqlite3.Connection, session_id: str, status: str, now: str) -> None:
    """The session's status, and when it changed."""
    conn.execute("UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?", (status, now, session_id))


def set_status_next_epoch(conn: sqlite3.Connection, session_id: str, status: str, now: str) -> tuple:
    """Set the status and move the session to its next epoch; the new epoch, as a one-column row."""
    return conn.execute("UPDATE sessions SET status = ?, epoch = epoch + 1, updated_at = ? WHERE id = ? "
                        "RETURNING epoch", (status, now, session_id)).fetchone()


def retired_still_queued(conn: sqlite3.Connection) -> list[tuple]:
    """Retired sessions whose status is still ``queued``: (id, chat_id, thread_ts, epoch)."""
    return conn.execute("SELECT id, chat_id, thread_ts, epoch FROM sessions WHERE status = 'queued' "
                        "AND retired_at IS NOT NULL ORDER BY id").fetchall()


def all_not_retired(conn: sqlite3.Connection) -> list[tuple]:
    """Every session that isn't retired: (id, chat_id, thread_ts, status)."""
    return conn.execute("SELECT id, chat_id, thread_ts, status FROM sessions WHERE retired_at IS NULL "
                        "ORDER BY id").fetchall()


def not_retired_in_scope(conn: sqlite3.Connection, scope: str, *, scope_id: str, chat: str, ts: str) -> list[tuple]:
    """A scope's sessions that aren't retired: (id, status, epoch, chat_id, thread_ts). ``scope`` is a key of
    ``IN_SCOPE``."""
    return conn.execute(f"SELECT id, status, epoch, chat_id, thread_ts FROM sessions WHERE retired_at IS NULL AND "
                        f"{IN_SCOPE[scope]} ORDER BY seq", {"id": scope_id, "chat": chat, "ts": ts}).fetchall()


def is_not_retired(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """Whether the session is still in use (1 or 0), as a one-column row."""
    return conn.execute("SELECT retired_at IS NULL FROM sessions WHERE id = ?", (session_id,)).fetchone()


def latest_successor(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """The id of the newest session that succeeded this one, as a one-column row."""
    return conn.execute("SELECT id FROM sessions WHERE predecessor = ? ORDER BY seq DESC LIMIT 1",
                        (session_id,)).fetchone()


def add_runs_lost_untold(conn: sqlite3.Connection, session_id: str, count: int) -> None:
    """Count more lost sub-agents the session hasn't been told of."""
    conn.execute("UPDATE sessions SET runs_lost_untold = runs_lost_untold + ? WHERE id = ?", (count, session_id))


def task_state(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """The state of the task of the session's thread, as a one-column row; None without a task."""
    return conn.execute("SELECT t.state FROM tasks t JOIN sessions s ON s.chat_id = t.chat_id "
                        "AND s.thread_ts = t.thread_ts WHERE s.id = ?", (session_id,)).fetchone()


def turn_owner(conn: sqlite3.Connection, turn_id: str) -> tuple | None:
    """The turn's session and whether it is retired: (id, 0 or 1)."""
    return conn.execute("SELECT s.id, s.retired_at IS NOT NULL FROM turns t JOIN sessions s "
                        "ON s.id = t.session_id WHERE t.id = ?", (turn_id,)).fetchone()


def add_wake(conn: sqlite3.Connection, *, wake_id: str, session_id: str, priority: int, reason: str,
             envelope: str, meta: str, now: str) -> bool:
    """Queue a wake (``meta`` is JSON text) unless one with its id exists; whether it was inserted."""
    return conn.execute(
        "INSERT INTO wakes (id, session_id, priority, reason, envelope, meta, state, created_at) "
        "VALUES (?, ?, ?, ?, ?, json(?), 'queued', ?) ON CONFLICT (id) DO NOTHING",
        (wake_id, session_id, priority, reason, envelope, meta, now)).rowcount == 1


def readd_wake(conn: sqlite3.Connection, *, wake_id: str, session_id: str, priority: int, reason: str,
               envelope: str | None, meta: str, redelivery: int, created_at: str) -> None:
    """Queue a wake moved from another session, with its redeliveries and age."""
    conn.execute("INSERT INTO wakes (id, session_id, priority, reason, envelope, meta, state, redelivery, "
                 "created_at) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
                 (wake_id, session_id, priority, reason, envelope, meta, redelivery, created_at))


def delete_wake(conn: sqlite3.Connection, wake_id: str) -> None:
    """Delete one wake."""
    conn.execute("DELETE FROM wakes WHERE id = ?", (wake_id,))


def queued_wakes_to_move(conn: sqlite3.Connection, session_id: str) -> list[tuple]:
    """The session's queued wakes, in the order they were queued:
    (id, priority, reason, envelope, meta, redelivery, created_at)."""
    return conn.execute(
        "SELECT id, priority, reason, envelope, meta, redelivery, created_at FROM wakes "
        "WHERE session_id = ? AND state = 'queued' ORDER BY rowid", (session_id,)).fetchall()


def drop_wake(conn: sqlite3.Connection, wake_id: str, now: str) -> None:
    """One wake is dropped."""
    conn.execute("UPDATE wakes SET state = 'dropped', done_at = ? WHERE id = ?", (now, wake_id))


def drop_session_queue(conn: sqlite3.Connection, session_id: str, now: str) -> list[tuple]:
    """Drop what is queued for the session; the ids, as one-column rows."""
    return conn.execute("UPDATE wakes SET state = 'dropped', done_at = ? WHERE session_id = ? "
                        "AND state = 'queued' RETURNING id", (now, session_id)).fetchall()


def drop_taken_wakes(conn: sqlite3.Connection, turn_id: str, now: str) -> list[tuple]:
    """Drop the wakes the turn holds; the ids, as one-column rows."""
    return conn.execute("UPDATE wakes SET state = 'dropped', done_at = ? WHERE turn_id = ? AND "
                        "state = 'taken' RETURNING id", (now, turn_id)).fetchall()


def give_wakes_to_turn(conn: sqlite3.Connection, wake_ids: Iterable[str], *, state: str, turn_id: str,
                       taken_at: str, done_at: str | None) -> None:
    """The queued ones of these wakes go to the turn, as ``state``."""
    conn.executemany(
        "UPDATE wakes SET state = ?, turn_id = ?, taken_at = ?, done_at = ? WHERE id = ? AND state = 'queued'",
        [(state, turn_id, taken_at, done_at, wake_id) for wake_id in wake_ids])


def taken_wake_ids(conn: sqlite3.Connection, turn_id: str) -> list[tuple]:
    """The ids of the wakes the turn holds, as one-column rows."""
    return conn.execute("SELECT id FROM wakes WHERE turn_id = ? AND state = 'taken' ORDER BY rowid",
                        (turn_id,)).fetchall()


def consume_taken_wakes(conn: sqlite3.Connection, turn_id: str, now: str) -> None:
    """The wakes the turn holds are done."""
    conn.execute("UPDATE wakes SET state = 'consumed', done_at = ? WHERE turn_id = ? AND state = 'taken'",
                 (now, turn_id))


def taken_wakes(conn: sqlite3.Connection, turn_id: str) -> list[tuple]:
    """The wakes the turn holds: (id, envelope, redelivery, meta)."""
    return conn.execute(
        "SELECT id, envelope, redelivery, meta FROM wakes WHERE turn_id = ? AND state = 'taken' ORDER BY rowid",
        (turn_id,)).fetchall()


def requeue_wake(conn: sqlite3.Connection, wake_id: str, *, add_redelivery: int, envelope: str,
                 resume_note: str) -> None:
    """A taken wake goes back to the queue, marked as handed back; ``resume_note`` is JSON ``true`` or ``false``."""
    conn.execute("UPDATE wakes SET state = 'queued', turn_id = NULL, taken_at = NULL, redelivery = redelivery + ?, "
                 "envelope = ?, meta = json_set(json_remove(meta, '$.confirmed_runs'), '$.resume_note', json(?), "
                 "'$.handed_back', json('true')) WHERE id = ?",
                 (add_redelivery, envelope, resume_note, wake_id))


def turns_holding_wakes(conn: sqlite3.Connection) -> list[tuple]:
    """The turns that hold wakes, by their oldest one: (turn_id, session_id)."""
    return conn.execute("SELECT turn_id, session_id FROM wakes WHERE state = 'taken' GROUP BY turn_id "
                        "ORDER BY min(created_at)").fetchall()


def sessions_with_queued_wakes(conn: sqlite3.Connection) -> list[tuple]:
    """The sessions with something queued, by its oldest wake, as one-column rows."""
    return conn.execute("SELECT session_id FROM wakes WHERE state = 'queued' GROUP BY session_id "
                        "ORDER BY min(created_at)").fetchall()


def done_wake_texts(conn: sqlite3.Connection, wake_ids: Sequence[str], kept: str) -> list[tuple]:
    """The consumed or dropped ones of these wakes: (id, envelope, and the text under ``meta``'s key ``kept``)."""
    marks = ", ".join("?" * len(wake_ids))
    return conn.execute(f"SELECT id, envelope, json_extract(meta, '$.{kept}') FROM wakes WHERE id IN ({marks}) "
                        "AND state IN ('consumed', 'dropped')", wake_ids).fetchall()


def replace_wake_texts(conn: sqlite3.Connection, changed: Iterable[tuple[str, str]], kept: str) -> None:
    """Give wakes the text they keep, each an (envelope, id), and remove ``meta``'s key ``kept``."""
    conn.executemany(f"UPDATE wakes SET envelope = ?, meta = json_remove(meta, '$.{kept}') WHERE id = ?", changed)


def registered_procs(conn: sqlite3.Connection) -> list[tuple]:
    """Every registered process: (pid, start_ticks, started_at, session_id)."""
    return conn.execute("SELECT pid, start_ticks, started_at, session_id FROM procs").fetchall()


def forget_procs(conn: sqlite3.Connection, procs: Iterable[tuple[int, int]]) -> None:
    """Remove processes from the registry, each a (pid, start_ticks)."""
    conn.executemany("DELETE FROM procs WHERE pid = ? AND start_ticks = ?", procs)


def held_review_items(conn: sqlite3.Connection) -> list[tuple]:
    """Open review items whose call is held, not parked yet, oldest first: (id, session_id)."""
    return conn.execute("SELECT id, session_id FROM review_items "
                        "WHERE state = 'open' AND parked = 0 AND native IS NOT NULL ORDER BY created_at").fetchall()


def open_review_items(conn: sqlite3.Connection, session_id: str) -> list[tuple]:
    """The ids of the session's open review items, as one-column rows."""
    return conn.execute("SELECT id FROM review_items WHERE session_id = ? AND state = 'open' "
                        "ORDER BY seq", (session_id,)).fetchall()


def place(conn: sqlite3.Connection, session_id: str) -> tuple | None:
    """The session with its chat and thread: (id, role, preset, agent, status, chat_id, thread_ts, chat kind,
    project_pid, project_name, thread title)."""
    return conn.execute(
        "SELECT s.id, s.role, s.preset, s.agent, s.status, s.chat_id, s.thread_ts, ch.kind, ch.project_pid, "
        "ch.project_name, t.title FROM sessions s LEFT JOIN chats ch ON ch.id = s.chat_id "
        "LEFT JOIN threads t ON t.chat_id = s.chat_id AND t.ts = s.thread_ts WHERE s.id = ?",
        (session_id,)).fetchone()
