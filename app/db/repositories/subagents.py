"""SQL on the helpers an agent started: ``runs``.

Each function runs one statement on the connection it is given: the open
one, or the transaction of the caller (``Tx``, ``Writes``), which executes
the same way. Opening transactions, and what a row means, is the caller's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:
    import sqlite3

#: The columns of a run's row, in the order its readers take them.
COLUMNS = ("id, seq, session_id, turn_id, parent_run_id, native_run_id, spawn_call_id, kind, agent_type, title, "
           "background, depth, state, source, started_at, ended_at, last_activity_at, tokens, tool_calls, "
           "last_tool, summary, transcript_ref, stop_requested_at, stopped_by, epoch")
NAMES = tuple(name.strip() for name in COLUMNS.split(","))


def by_native_id(conn: sqlite3.Connection, session_id: str, native_run_id: str) -> tuple | None:
    """The session's run with this runtime id: (id, state, parent_run_id, source)."""
    return conn.execute("SELECT id, state, parent_run_id, source FROM runs WHERE session_id = ? AND native_run_id = ?",
                        (session_id, native_run_id)).fetchone()


def id_by_native_id(conn: sqlite3.Connection, session_id: str, native_run_id: str) -> tuple | None:
    """The store id of the session's run with this runtime id, as a one-column row."""
    return conn.execute("SELECT id FROM runs WHERE session_id = ? AND native_run_id = ?",
                        (session_id, native_run_id)).fetchone()


def insert(conn: sqlite3.Connection, *, run_id: str, seq: int, session_id: str, turn_id: str | None,
           parent_run_id: str | None, native_run_id: str, spawn_call_id: str | None, kind: str,
           agent_type: str | None, title: str | None, background: int, depth: int, state: str, source: str,
           started_at: str, last_activity_at: str, transcript_ref: str | None, epoch: int) -> None:
    """Store a new run; ``transcript_ref`` is JSON text."""
    conn.execute("INSERT INTO runs (id, seq, session_id, turn_id, parent_run_id, native_run_id, spawn_call_id, kind, "
                 "agent_type, title, background, depth, state, source, started_at, last_activity_at, transcript_ref, "
                 "epoch) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, json(?), ?)",
                 (run_id, seq, session_id, turn_id, parent_run_id, native_run_id, spawn_call_id, kind, agent_type,
                  title, background, depth, state, source, started_at, last_activity_at, transcript_ref, epoch))


def restart(conn: sqlite3.Connection, run_id: str, *, state: str, turn_id: str | None, epoch: int, now: str) -> None:
    """An ended run works again: its end and any stop asked for are cleared."""
    conn.execute("UPDATE runs SET state = ?, ended_at = NULL, turn_id = coalesce(?, turn_id), epoch = ?, "
                 "last_activity_at = ?, stop_requested_at = NULL, stopped_by = NULL WHERE id = ?",
                 (state, turn_id, epoch, now, run_id))


def set_ended_at(conn: sqlite3.Connection, run_id: str, ended_at: str) -> None:
    """When the run ended."""
    conn.execute("UPDATE runs SET ended_at = ? WHERE id = ?", (ended_at, run_id))


def live_by_native_id(conn: sqlite3.Connection, session_id: str, native_run_id: str) -> tuple | None:
    """The session's working run with this runtime id: (id, stopped_by)."""
    return conn.execute("SELECT id, stopped_by FROM runs WHERE session_id = ? AND native_run_id = ? AND state IN "
                        "('running', 'waiting')", (session_id, native_run_id)).fetchone()


def finish(conn: sqlite3.Connection, run_id: str, *, state: str, ended_at: str, last_activity_at: str | None,
           tokens: int, tool_calls: int, last_tool: str | None, summary: str | None, stopped_by: str | None) -> None:
    """Close a run with its numbers; a None last activity or last tool keeps the stored one."""
    conn.execute(
        "UPDATE runs SET state = ?, ended_at = ?, last_activity_at = coalesce(?, last_activity_at), tokens = ?, "
        "tool_calls = ?, last_tool = coalesce(?, last_tool), summary = ?, stopped_by = ? WHERE id = ?",
        (state, ended_at, last_activity_at, tokens, tool_calls, last_tool, summary, stopped_by, run_id))


def finish_gone(conn: sqlite3.Connection, session_id: str, native_run_id: str, *, ended_at: str) -> tuple | None:
    """Close a working run nobody lists any more, ``stopped`` if a stop was asked for, else ``finished``:
    (id, state, tokens, tool_calls, last_tool, stopped_by), or None when it wasn't working."""
    return conn.execute("UPDATE runs SET state = CASE WHEN stopped_by IS NULL THEN 'finished' ELSE 'stopped' END, "
                        "ended_at = ? WHERE session_id = ? AND native_run_id = ? AND state IN ('running', 'waiting') "
                        "RETURNING id, state, tokens, tool_calls, last_tool, stopped_by",
                        (ended_at, session_id, native_run_id)).fetchone()


def change_state(conn: sqlite3.Connection, session_id: str, native_run_id: str, *, new: str, old: str) -> tuple | None:
    """Move a run from one state to another: (id, stop_requested_at, stopped_by), or None when it isn't in ``old``."""
    return conn.execute("UPDATE runs SET state = ? WHERE session_id = ? AND native_run_id = ? AND state = ? "
                        "RETURNING id, stop_requested_at, stopped_by", (new, session_id, native_run_id, old)).fetchone()


def set_background(conn: sqlite3.Connection, session_id: str, native_run_id: str) -> tuple | None:
    """Mark a working run as background: (id, state, stop_requested_at, stopped_by), or None when nothing changed."""
    return conn.execute("UPDATE runs SET background = 1 WHERE session_id = ? AND native_run_id = ? AND background = 0 "
                        "AND state IN ('running', 'waiting') RETURNING id, state, stop_requested_at, stopped_by",
                        (session_id, native_run_id)).fetchone()


def set_stop_requested(conn: sqlite3.Connection, session_id: str, native_run_id: str, *, at: str,
                       by: str) -> tuple | None:
    """Record who asked a working run to stop and when: (id, state), or None when it isn't working."""
    return conn.execute("UPDATE runs SET stop_requested_at = ?, stopped_by = ? WHERE session_id = ? AND "
                        "native_run_id = ? AND state IN ('running', 'waiting') RETURNING id, state",
                        (at, by, session_id, native_run_id)).fetchone()


def live_with_place(conn: sqlite3.Connection, session_id: str | None, before_epoch: int | None) -> list[tuple]:
    """The working runs, in start order, with their chat and thread: every one, or only those of ``session_id``
    and of epochs before ``before_epoch``."""
    return conn.execute(
        "SELECT r.id, r.session_id, r.native_run_id, r.turn_id, r.epoch, r.tokens, r.tool_calls, r.last_tool, "
        "s.chat_id, s.thread_ts FROM runs r JOIN sessions s ON s.id = r.session_id "
        "WHERE r.state IN ('running', 'waiting') AND (:session IS NULL OR r.session_id = :session) "
        "AND (:before IS NULL OR r.epoch < :before) ORDER BY r.seq",
        {"session": session_id, "before": before_epoch}).fetchall()


def mark_lost(conn: sqlite3.Connection, run_id: str, ended_at: str) -> None:
    """The run's process ended without saying how the run went."""
    conn.execute("UPDATE runs SET state = 'lost', ended_at = ?, stopped_by = NULL WHERE id = ?", (ended_at, run_id))


def counts_by_session(conn: sqlite3.Connection, session_ids: Sequence[str], kinds: Sequence[str]) -> sqlite3.Cursor:
    """A cursor over each session's runs by state: (session_id, running, waiting, finished, failed, stopped, lost,
    total, tokens). ``kinds`` narrows it to those run kinds, when any."""
    marks = ", ".join("?" * len(session_ids))
    kind_clause = f" AND kind IN ({', '.join('?' * len(kinds))})" if kinds else ""
    return conn.execute(
        "SELECT session_id, sum(state = 'running'), sum(state = 'waiting'), sum(state = 'finished'), "
        "sum(state = 'failed'), sum(state = 'stopped'), sum(state = 'lost'), count(*), sum(tokens) FROM runs "
        f"WHERE session_id IN ({marks}){kind_clause} GROUP BY session_id", (*session_ids, *kinds))


def page(conn: sqlite3.Connection, session_id: str, *, after_seq: int, before_seq: int | None, top_only: bool,
         states: Sequence[str], kinds: Sequence[str], backwards: bool, limit: int) -> list[tuple]:
    """Up to ``limit`` of the session's runs (``COLUMNS``) between two seqs, newest first when ``backwards``.
    ``top_only`` leaves out runs another run started; ``states`` and ``kinds`` filter, when any."""
    where = ["session_id = ?", "seq > ?"]
    params: list[Any] = [session_id, after_seq]
    if before_seq is not None:
        where.append("seq < ?")
        params.append(before_seq)
    if top_only:
        where.append("parent_run_id IS NULL")
    for column, values in (("state", states), ("kind", kinds)):
        if values:
            where.append(f"{column} IN ({', '.join('?' * len(values))})")
            params.extend(values)
    return conn.execute(f"SELECT {COLUMNS} FROM runs WHERE {' AND '.join(where)} "
                        f"ORDER BY seq {'DESC' if backwards else 'ASC'} LIMIT ?", (*params, limit)).fetchall()


def get(conn: sqlite3.Connection, run_id: str) -> tuple | None:
    """One run's row (``COLUMNS``)."""
    return conn.execute(f"SELECT {COLUMNS} FROM runs WHERE id = ?", (run_id,)).fetchone()


def ancestors(conn: sqlite3.Connection, run_id: str) -> list[tuple]:
    """The run and every run above it, the topmost first: (id, title, kind, depth, state)."""
    return conn.execute(
        "WITH RECURSIVE up(id, hops) AS (SELECT ?, 0 UNION ALL SELECT r.parent_run_id, up.hops + 1 FROM runs r "
        "JOIN up ON r.id = up.id WHERE r.parent_run_id IS NOT NULL) "
        "SELECT r.id, r.title, r.kind, r.depth, r.state FROM runs r JOIN up ON r.id = up.id ORDER BY up.hops DESC",
        (run_id,)).fetchall()


def child_counts(conn: sqlite3.Connection, run_id: str) -> tuple:
    """How many runs this one started itself: (total, running, waiting)."""
    return conn.execute("SELECT count(*), coalesce(sum(state = 'running'), 0), "
                        "coalesce(sum(state = 'waiting'), 0) FROM runs WHERE parent_run_id = ?",
                        (run_id,)).fetchone()


def transcript_source(conn: sqlite3.Connection, run_id: str) -> tuple | None:
    """What reading a run's transcript needs: (session_id, native_run_id, summary, transcript_ref, and the
    session's native_id)."""
    return conn.execute(
        "SELECT r.session_id, r.native_run_id, r.summary, r.transcript_ref, s.native_id FROM runs r "
        "JOIN sessions s ON s.id = r.session_id WHERE r.id = ?", (run_id,)).fetchone()


def native_of(conn: sqlite3.Connection, run_id: str) -> tuple | None:
    """The run's (session_id, native_run_id)."""
    return conn.execute("SELECT session_id, native_run_id FROM runs WHERE id = ?", (run_id,)).fetchone()


def natives_in_states(conn: sqlite3.Connection, session_id: str, states: Sequence[str]) -> list[tuple]:
    """The session's runs in these states, in start order: (id, native_run_id)."""
    return conn.execute(
        f"SELECT id, native_run_id FROM runs WHERE session_id = ? AND state IN ({', '.join('?' * len(states))}) "
        "ORDER BY seq", (session_id, *states)).fetchall()


def live_natives(conn: sqlite3.Connection, session_ids: Sequence[str], kinds: Sequence[str]) -> list[tuple[str, str]]:
    """The sessions' working runs, of these ``kinds`` when any: (session_id, native_run_id)."""
    kind_clause = f" AND kind IN ({', '.join('?' * len(kinds))})" if kinds else ""
    return conn.execute(f"SELECT session_id, native_run_id FROM runs WHERE session_id IN "
                        f"({', '.join('?' * len(session_ids))}) AND state IN ('running', 'waiting'){kind_clause}",
                        (*session_ids, *kinds)).fetchall()


def _tree(top: Sequence[str]) -> str:
    """The ``tree(id, level)`` clause of the runs under ``top``; its parameters are ``top`` and the depth."""
    return ("WITH RECURSIVE tree(id, level) AS (SELECT id, 0 FROM runs WHERE id IN "
            f"({', '.join('?' * len(top))}) UNION ALL SELECT r.id, tree.level + 1 FROM runs r JOIN tree "
            "ON r.parent_run_id = tree.id WHERE tree.level + 1 < ?) ")


def descendants(conn: sqlite3.Connection, top: Sequence[str], depth: int) -> list[tuple]:
    """The runs (``COLUMNS``) below ``top`` within ``depth`` levels in all, in start order."""
    return conn.execute(_tree(top) + f"SELECT {', '.join('runs.' + n for n in NAMES)} FROM runs "
                        "JOIN tree ON tree.id = runs.id WHERE tree.level > 0 ORDER BY runs.seq",
                        (*top, depth)).fetchall()


def tree_child_counts(conn: sqlite3.Connection, top: Sequence[str], depth: int) -> list[tuple]:
    """The direct children of ``top`` and of the runs below it within ``depth`` levels:
    (parent_run_id, total, running, waiting)."""
    return conn.execute(_tree(top) + "SELECT parent_run_id, count(*), sum(state = 'running'), sum(state = 'waiting') "
                        "FROM runs WHERE parent_run_id IN (SELECT id FROM tree) GROUP BY parent_run_id",
                        (*top, depth)).fetchall()
