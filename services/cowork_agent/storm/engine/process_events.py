"""What a session's process reports, and what the engine does then: idle, a turn's end, a crash, a failed store write.

Part of ``Engine`` (``engine.engine``), which holds the state and starts everything.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable

from app.db.repositories import sessions as sessions_db, turns as turns_db
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.engine import records
from services.cowork_agent.storm.engine.places import write_index_row
from services.cowork_agent.storm.engine.ports import RunsAggregate, RunsListener, Writes
from services.cowork_agent.storm.engine.session import LiveSession, Meta, Outcome
from services.cowork_agent.storm.runs import records as run_records
from services.cowork_agent.storm.store import RESUME_NOTE, hand_back, last_step

log = logging.getLogger(__name__)

IDLE_RELEASE_S = 10 * 60
#: How often the engine tries to settle a session whose store write failed
#: (closed and held until then, so its taken wakes go back before any new turn).
STORE_RETRY_S = 10.0
STORE_FAILED = "because the store could not record it"
#: A session's run aggregate goes on the stream at most this often (ch 14 §2.1).
RUNS_INTERVAL_S = 1.0


class ProcessEvents:
    """What a ``LiveSession`` tells the engine about its process."""

    def first_token(self, turn) -> None:
        self._first_token.append((turn.first_token - turn.started) * 1000)

    def index_row(self, live: LiveSession, totals: dict[str, int] | None = None) -> None:
        """Today's session-index row for this session (observation unchanged,
        ch 07 §11), written off the loop."""
        native_id = live.native_id
        if not native_id:
            return

        async def write() -> None:
            usage = totals if totals is not None else await self.store.read(
                lambda conn: records.usage_totals(conn, live.meta.id))
            ok = await asyncio.to_thread(write_index_row, session_id=live.meta.id, agent=live.meta.agent,
                                         cwd=live.spec.cwd, native_id=native_id, usage=usage,
                                         updated_ms=int(self.clock.time() * 1000))
            if not ok:
                log.warning("storm: no session-index row for %s (its folder %s has no project home)",
                            live.meta.id, live.spec.cwd)
        self._spawn(write(), f"storm-index:{live.meta.id}")

    def became_idle(self, live: LiveSession) -> None:
        """Idle now (ch 07 §2): recycle, release a process whose update
        cleared an override, or apply a pending effort, at once; otherwise
        release the process after ``IDLE_RELEASE_S``."""
        self._cancel_timer(live.meta.id)
        if not live.idle or self._closing:
            return
        if live.recycle or live.respawn or live.pending_effort is not None:
            self._spawn(self._at_idle(live), f"storm-idle:{live.meta.id}")
        else:
            self._timers[live.meta.id] = self.clock.call_later(
                IDLE_RELEASE_S, lambda: self._spawn(self._release(live, "idle"), f"storm-release:{live.meta.id}"))

    def became_busy(self, live: LiveSession) -> None:
        self._cancel_timer(live.meta.id)

    def runs_changed(self, live: LiveSession) -> None:
        """The session's sub-agents changed: its aggregate goes out at most
        once every ``RUNS_INTERVAL_S``, the first change at once and the
        ones after it together when the interval is up (a timer the change
        arms, never a poll)."""
        key = f"runs:{live.meta.id}:{live.epoch}"
        if key in self._timers:
            return                          # already due: it reads the counts when it fires
        wait = 0.0 if live.runs_sent_at is None else live.runs_sent_at + RUNS_INTERVAL_S - self.clock.monotonic()
        if wait <= 0:
            self._send_runs(live)
        else:
            self._timer(key, wait, lambda: self._send_runs(live))

    def _send_runs(self, live: LiveSession) -> None:
        live.runs_sent_at = self.clock.monotonic()
        running, waiting, tokens = live.runs_counts()
        aggregate = RunsAggregate(live.meta.id, live.meta.chat_id, live.meta.thread_ts, running, waiting, tokens)
        for listener in self._listeners:
            if not isinstance(listener, RunsListener):
                continue
            try:
                listener.runs(aggregate)
            except Exception:  # noqa: BLE001 - a listener can't stop the record
                log.exception("storm: a listener failed on %s's run aggregate", live.meta.id)

    def reconcile_runs(self, live: LiveSession) -> None:
        """Reconcile the session's runs with its CLI's files, off the pump."""
        self._spawn(live.reconcile_runs(), f"storm-runs:{live.meta.id}")

    async def turn_ended(self, live: LiveSession, outcome: Outcome, retryable: c.Error | None) -> None:
        """A turn's wakes are settled: a completed turn ends any backoff and
        its pool's overload; a retried one starts or grows the backoff, and
        an overload makes its pool warn (ch 07 §5.1)."""
        if outcome == "completed":
            self._backoff.pop(live.meta.id, None)
            if live.pool in self._overloaded:
                self._overloaded.discard(live.pool)
                await self._refresh_pool(live.pool)
        elif outcome == "retry":
            live.backed_off = True
            if live.took_input:
                self._retry_later(live.meta.id, retryable.code if retryable else "the CLI stopped")
            else:                           # it died before it took the message: a failed start
                await self._start_failed(live.meta.id, "its process ended before it took the message")
            if retryable is not None and live.pool not in self._overloaded:
                self._overloaded.add(live.pool)
                await self._refresh_pool(live.pool)
        self.became_idle(live)
        self.kick()

    def session_closed(self, live: LiveSession, *, unexpected: bool) -> None:
        """Its process is gone. One that ended on its own (a crash, even right
        after it started) backs the session off before the next start."""
        if self._live.get(live.meta.id) is live:
            del self._live[live.meta.id]
            self.advisory.forget_session(live.meta.id)
        self._cancel_timer(live.meta.id)
        if unexpected and not self._closing and not live.backed_off:
            if live.took_input:
                self._retry_later(live.meta.id, "its process ended")
            else:
                # Counted here, not in the task: until it is, the session looks ready to start again.
                held = self._count_failed_start(live.meta.id, "its process ended before it took the message")
                if held is not None:
                    self._spawn(self._say_start_failed(live.meta.id, held), f"storm-start-failed:{live.meta.id}")
        self.kick()

    def fenced(self, live: LiveSession) -> None:
        """Its epoch moved on: the process is stale. Nothing it says is kept;
        it is closed."""
        self._abandon(live, "fenced")

    def unusable(self, live: LiveSession) -> None:
        """The store failed recording it: nothing it does can be kept, so it
        is closed, and the session is held (not admitted) until a write
        settles it as boot recovery would: its running turn interrupted, its
        taken wakes handed back, on a new epoch. So those wakes never stay
        behind a newer turn."""
        self._abandon(live, "store_failed")
        self._store_failed.add(live.meta.id)
        self.run_later(f"store-retry:{live.meta.id}", STORE_RETRY_S,
                       lambda: self._settle_store_failed(live.meta.id))

    async def _settle_store_failed(self, session_id: str) -> None:
        if session_id not in self._store_failed or self._closing:
            return
        try:
            meta = await self.meta(session_id)

            def settle(w: Writes) -> None:
                epoch = sessions_db.set_cold_next_epoch(w, session_id, w.now)
                requeued: list[str] = []
                for (turn_id,) in turns_db.running_turns(w, session_id):
                    note = RESUME_NOTE.format(step=last_step(w.tx.conn, turn_id), why=STORE_FAILED)
                    turns_db.interrupt_store_failed(w, turn_id, w.now)
                    back, _ = hand_back(w.tx, turn_id, note, now=w.now, counts=False)   # not the message's fault
                    w.append("turn.finished", {"status": "interrupted", "reason": "store_failed",
                                               "wakes_requeued": back}, **meta.ids.columns(turn_id=turn_id,
                                                                                          epoch=epoch))
                    requeued += back
                for (item,) in sessions_db.open_native_items(w, session_id):
                    self.park_item(w, session_id, item, "process_ended")      # its call died with the process
                lost = run_records.lose(w, now=w.now, session_id=session_id).get(session_id, [])
                w.append("session", {"status": "cold", "reason": "store_failed", "wakes_requeued": requeued,
                                     "runs_lost": lost}, **meta.ids.columns(epoch=epoch))
            await self.write(settle)
        except Exception as exc:  # noqa: BLE001 - the store still fails: stay held, try again later
            log.warning("storm: session %s is still held: the store can't settle it yet (%s)", session_id,
                        getattr(exc, "message", exc))
            self.run_later(f"store-retry:{session_id}", STORE_RETRY_S,
                           lambda: self._settle_store_failed(session_id))
            return
        self._store_failed.discard(session_id)
        self.kick()

    def _abandon(self, live: LiveSession, reason: str) -> None:
        live.close_reason = live.close_reason or reason
        if self._live.get(live.meta.id) is live:
            del self._live[live.meta.id]
            self.advisory.forget_session(live.meta.id)
        if live.session is not None:
            self._spawn(live.session.close(), f"storm-{reason}:{live.meta.id}")

    async def rate_limit(self, live: LiveSession, event: c.RateLimit) -> None:
        """One window's report goes to the space advisory, the one source of
        usage facts: the pool follows from its change (``_usage_changed``)."""
        self.advisory.record_usage(live.meta.agent, live.account, event)

    async def credentials_changed(self, live: LiveSession) -> None:
        """A runtime saw a new login (the person reconnected, ch 07 §8). The
        account is read at every start anyway, so new processes start in the
        new account's pool; the processes that started before ``live`` did (and
        ``live``) hold the old login and are recycled at their next idle
        boundary. One started since has the new login and is left alone."""
        agent = live.meta.agent
        targets = [other for other in self._live.values()
                   if other.meta.agent == agent and other.attached_at <= live.attached_at and not other.recycle]
        for other in targets:
            other.recycle = True        # taken now: the same change reported twice recycles once
        now_pool = await self._current_pool(agent)
        if targets:
            await self._recycle(targets, lambda w, ids: w.append(
                "pool", {"pool": live.pool, "recycle": ids, "reason": "credentials_changed", "now": now_pool}))

    async def recycle(self, pick: Callable[[Meta], bool], record: Callable[[Writes, list[str]], None]) -> None:
        """Recycle each live process whose session ``pick`` takes at its next
        idle boundary, its conversation kept; ``record(w, ids)`` in the same
        transaction."""
        await self._recycle([live for live in self._live.values() if pick(live.meta) and not live.recycle], record)

    async def _recycle(self, targets: list[LiveSession], record: Callable[[Writes, list[str]], None]) -> None:
        ids = [live.meta.id for live in targets]

        def mark(w: Writes) -> None:
            sessions_db.mark_recycle_pending(w.tx.conn, ids, w.now)
            record(w, ids)
        await self.write(mark)
        for live in targets:
            live.recycle = True
            if live.idle:
                self.became_idle(live)

    async def _release(self, live: LiveSession, reason: str) -> None:
        async with live.lock:
            if live.idle and self._live.get(live.meta.id) is live:
                await live.close(reason)

    async def _at_idle(self, live: LiveSession) -> None:
        async with live.lock:
            if not live.idle or self._live.get(live.meta.id) is not live:
                return
            if live.recycle or live.respawn:
                await live.close("recycle" if live.recycle else "updated")
                return
            effort, live.pending_effort = live.pending_effort, None
            await live.update(effort=effort)
        self.became_idle(live)
