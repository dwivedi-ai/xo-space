"""The queue of messages for a session (the `wakes` table): give them back after a failure, and clear what must not stay."""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Iterable

from app.core.redact import redact
from app.db.connection import Tx
from app.db.repositories import intents, sessions as sessions_db, turns as turns_db
from app.utils.timestamps import parse_ts

RESUME_NOTE = "Your previous turn was interrupted after {step} {why}; check the state before redoing anything."
#: A wake whose turn failed this many times (a retryable error, a crash) is
#: dropped the next time, with a `session` event the person sees, so a bad
#: message can't loop (a bound on retries, not a cap on work, §0.17). A
#: restart or shutdown says nothing about the message and doesn't count.
MAX_REDELIVERIES = 3


def hand_back(tx: Tx, turn_id: str, note: str, *, now: str, counts: bool) -> tuple[list[str], list[str]]:
    """Give a turn's taken wakes back to the queue with ``note`` before them,
    at least once (ch 07 §9.3). ``counts``: the turn ended on a failure (a
    retryable error, a crash), so the hand-back counts toward
    ``MAX_REDELIVERIES``; a wake already at the bound is dropped instead. A
    restart's doesn't count. One note per hand-back: it goes before the
    first wake (they run in that order, batched), and an earlier note is
    removed, never stacked: the wake's ``meta.resume_note`` marks one, so a
    person's own words are never taken for it. Every wake handed back is
    marked ``meta.handed_back`` (a session waiting on a decision runs only a
    new message, ch 07 §6). Returns (requeued, dropped). Boot recovery and
    the engine use it alike. A retired session's wakes are dropped and
    scrubbed instead (§0.112): nothing delivers them any more (a session is
    retired with a wake taken only when its project is removed, which leaves
    it no successor), and they hold the person's words as typed; they are in
    neither list. So are the wakes of a session the founder stopped, by the
    rule ``Writes.wake`` keeps for every wake (w2-w3 design §3.1): a Stop
    drops what is queued, so a turn it cut short (a crash or a restart
    before the halt) never hands its input back. A ``wake.dropped`` event
    says so."""
    session_id, retired = sessions_db.turn_owner(tx, turn_id) or (None, 0)
    # A ``now`` that doesn't read as a time can't tell a hold has ended: it keeps holding (as ``Intent.live``).
    at = stamp.timestamp() if (stamp := parse_ts(now)) is not None else -math.inf
    hold = intents.session_run(tx.conn, session_id, at) if session_id and not retired else None
    if retired or (hold is not None and hold.value == "stopped"):
        gone = [r[0] for r in sessions_db.drop_taken_wakes(tx, turn_id, now)]
        scrub(tx, gone)
        if hold is not None and gone:
            tx.append("wake.dropped", {"ids": gone, "reason": "stopped"}, session_id=session_id)
        return [], []
    requeued, dropped = [], []
    for wake_id, envelope, redelivery, meta in sessions_db.taken_wakes(tx, turn_id):
        if counts and redelivery >= MAX_REDELIVERIES:
            sessions_db.drop_wake(tx, wake_id, now)
            scrub(tx, [wake_id])
            dropped.append(wake_id)
            continue
        body = envelope or ""
        if json.loads(meta).get("resume_note"):
            body = body.partition("\n\n")[2]
        noted = not requeued            # the first wake handed back carries the one note
        text = (f"{note}\n\n{body}" if body else note) if noted else body
        # The runs a "now" confirmed (§0.68) were counted for the turn that ended (often with its process):
        # it confirms none of the next turn's, so that interrupt asks again.
        sessions_db.requeue_wake(tx, wake_id, add_redelivery=1 if counts else 0, envelope=text,
                                 resume_note="true" if noted else "false")
        requeued.append(wake_id)
    return requeued, dropped


#: The wake's ``meta`` key holding what its envelope becomes once it is done
#: (``Wake.kept``).
KEPT = "kept"


def scrub(tx: Tx, wake_ids: Iterable[str]) -> None:
    """Wakes that are done (consumed or dropped) keep only what the store may
    keep (§0.112): an envelope that quoted the person's words as typed
    becomes its ``kept`` text, quoting the stored, redacted row; any other
    envelope is redacted as it stands (a relay's note, an answer, a
    request's text). Call it in the transaction that ends them; a wake still
    queued or taken keeps its original. A transaction that changes one
    empties the write-ahead log once it commits (``Tx.erasing``), where the
    original would otherwise outlive it."""
    ids = list(wake_ids)
    done = sessions_db.done_wake_texts(tx, ids, KEPT) if ids else []
    changed = []
    for wake_id, envelope, kept in done:
        if kept is None and envelope is None:
            continue
        clean = kept if kept is not None else redact(envelope)
        if clean != envelope:
            changed.append((clean, wake_id))
    sessions_db.replace_wake_texts(tx.conn, changed, KEPT)
    if changed:
        tx.erasing()


def dropped_message(why: str) -> str:
    """What the person reads when a wake was dropped."""
    return (f"Couldn't run your message: it was tried {MAX_REDELIVERIES + 1} times and each try ended {why}. "
            "Send it again once that is fixed.")


def last_step(conn: sqlite3.Connection, turn_id: str | None) -> str:
    """The title of the turn's last tool step, or "it started"."""
    row = turns_db.last_tool_step(conn, turn_id) if turn_id else None
    title = json.loads(row[0]).get("title") if row else None
    return f"“{title}”" if title else "it started"
