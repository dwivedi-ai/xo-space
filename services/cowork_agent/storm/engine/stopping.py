"""Ending work: stop a turn or a sub-agent, halt a session, pause and resume it.

Part of ``Engine`` (``engine.engine``), which holds the state and starts everything.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import AsyncIterator, Callable, Sequence

from app.db.repositories import sessions as sessions_db
from services.cowork_agent.storm.control import sweep
from services.cowork_agent.storm.control.halt import EVENT as HALT_EVENT, Halted
from services.cowork_agent.storm.engine.model import StopResult, Unsupported
from services.cowork_agent.storm.engine.ports import Writes
from services.cowork_agent.storm.engine.session import STOP_CLOSE, TURN_ENDED, LiveSession, Turn, native
from services.cowork_agent.storm.engine.turn_input import _runs_an_interrupt_stops

log = logging.getLogger(__name__)

#: How long a halt's interrupt waits for the turn to end before the runtime
#: ends the process (a Stop waits ``session.STOP_GRACE_S``): the release
#: comes right after, so waiting longer only lets a turn that ignores the
#: interrupt run on.
HALT_GRACE_S = 1.0


class Stopping:
    """Stop, halt, pause and resume a session or its sub-agents."""

    async def stop(self, session_id: str, *, by: str) -> StopResult:
        """Stop the running turn and the live sub-agents: each sub-agent
        where the runtime stops them, then the turn; after the grace the
        process group (ch 07 §7). With only sub-agents running, they are
        stopped. Records ``turn.stopped {by, last_step}`` for a turn; the
        session stays resumable. The 3-second Undo is the UI's (sedc 09 #1)."""
        await self.meta(session_id)
        live = self._live.get(session_id)
        if live is None:
            return StopResult(False)
        async with live.lock:
            turn_id, acted = await live.stop(by=by)
        return StopResult(acted, turn_id)

    async def halt(self, session_id: str, *, reason: str, by: str) -> Halted:
        """End everything the session runs, now (plan W3), in three phases:
        the running turn and its live sub-agents are interrupted (as by
        ``stop``, with ``HALT_GRACE_S``); the process is released, idle or
        not, so no CLI is left that could start a turn by itself; then every
        process still carrying the session's marker is stopped, whatever
        epoch started it (``control.sweep``). One ``session.halted`` event
        records why, who asked (``by``), what was killed and how long each
        phase took. A cold session gets the sweep alone.

        The mechanism only: it decides nothing and holds nothing back. A
        caller that wants the session to stay ended records that first (the
        founder's intent, ``control.founder``), so admission starts nothing
        for it after.
        A turn the release ends is stopped by ``by``: its wakes are consumed,
        as a Stop's are, never handed back. A stop that can't be recorded
        still releases and sweeps; a halt that can't be recorded is logged
        and still returns what it did."""
        meta = await self.meta(session_id)
        loop = asyncio.get_running_loop()
        started = loop.time()
        turn_id, interrupted, released = None, False, False
        interrupt_s = release_s = 0.0
        live = self._live.get(session_id)
        if live is not None:
            async with live.lock:
                try:
                    turn_id, interrupted = await live.stop(by=by, grace_s=HALT_GRACE_S)
                except Exception:  # noqa: BLE001 - the release below ends the turn all the same
                    log.exception("storm: halting %s: its stop failed; releasing its process", session_id)
                stopped_at = loop.time()
                interrupt_s = stopped_at - started
                released = live.session is not None and not live.ended
                try:
                    await live.close(STOP_CLOSE)
                except Exception:  # noqa: BLE001 - the sweep below still stops what it ran
                    log.exception("storm: halting %s: closing its process failed; sweeping its marker", session_id)
                release_s = loop.time() - stopped_at
        swept = await sweep.sweep(self.space, session_id)
        halted = Halted(session_id=session_id, reason=reason, by=by, turn_id=turn_id, interrupted=interrupted,
                        released=released, swept=swept, interrupt_s=interrupt_s, release_s=release_s,
                        total_s=loop.time() - started)

        def record(w: Writes) -> None:
            status, epoch = sessions_db.status_and_epoch(w, session_id)
            w.append(HALT_EVENT, halted.record(status), **meta.ids.columns(epoch=epoch))
        try:
            await self.write(record)
        except Exception:  # noqa: BLE001 - what it did can't be undone: said in the log instead
            log.exception("storm: session %s was halted (%s, by %s; %s) but the store couldn't record it",
                          session_id, reason, by, swept.record())
        if swept.survived:
            log.error("storm: halting %s left %d marked process(es) running: %s", session_id, len(swept.survived),
                      [proc.row() for proc in swept.survived])
        return halted

    @contextlib.asynccontextmanager
    async def between_inputs(self, session_id: str) -> AsyncIterator[bool]:
        """Hold the session's operations (no input is sent to it, no Stop or
        update runs) and say whether it is between inputs: no process, an
        idle one (the runtime said its CLI is done with its input, so never
        between an input's turns), or one whose end is recorded. What retires
        a session runs inside (ch 11 §6.2: never mid-turn); one starting is
        ``starting`` in the store, and a start that finds it retired doesn't
        happen."""
        live = self._live.get(session_id)
        if live is None:
            yield True
            return
        async with live.lock:
            yield live.idle or live.status() == "cold"

    def retired(self, session_id: str) -> None:
        """The session was retired (its successor carries its conversation,
        ch 11 §6.2): its process is released at once if idle, else when its
        turn ends. Nothing new is admitted for it."""
        live = self._live.get(session_id)
        if live is not None:
            live.recycle = True
            if live.idle:
                self.became_idle(live)

    async def stop_run(self, session_id: str, native_run_id: str, *, by: str) -> bool:
        """Stop one sub-agent (ch 14 §4.3), at once: the 3-second Undo is the
        UI's (sedc 09 #1). Its ``stop_requested_at`` is recorded; only the
        run's own end event confirms the stop. ``Unsupported`` (501,
        ``runs.stop``) where the runtime can't stop one. False when the run
        isn't working in a live process."""
        meta = await self.meta(session_id)
        if not native(self._runtime_or_refuse(meta.agent).features().features, "runs.stop"):
            raise Unsupported("runs.stop", f"{meta.agent} can't stop one sub-agent; stop the session to stop them all.")
        live = self._live.get(session_id)
        if live is None:
            return False
        async with live.lock:
            return await live.stop_run(native_run_id, by=by)

    async def stop_runs(self, session_id: str, native_run_ids: Sequence[str], *, by: str) -> list[str]:
        """Stop several sub-agents of a session together, its root agent
        running on (ch 14 §4.3, "stop all"); as ``stop_run`` for each, in
        one hold of the session. ``Unsupported`` (501, ``runs.stop``) where
        the runtime can't stop one, whether or not any is working. Returns
        the native ids a stop was sent to."""
        meta = await self.meta(session_id)
        if not native(self._runtime_or_refuse(meta.agent).features().features, "runs.stop"):
            raise Unsupported("runs.stop", f"{meta.agent} can't stop one sub-agent; stop the session to stop them all.")
        live = self._live.get(session_id)
        if live is None or not native_run_ids:
            return []
        async with live.lock:
            return await live.stop_runs(native_run_ids, by=by)

    async def pause(self, session_id: str, *, reason: str, also: Callable[[Writes], None] | None = None) -> None:
        """No new turns for the session until ``resume`` (the loop breaker,
        ch 15 §9). A running turn goes on; ``stop`` it to end it. Its wakes
        stay queued."""
        await self._set_paused(session_id, reason, also)

    async def resume(self, session_id: str, *, also: Callable[[Writes], None] | None = None,
                     lifting: str | None = None) -> bool:
        """Lift the session's pause; False, doing nothing, while it's a held pause and ``lifting`` doesn't name it."""
        held = self._paused.get(session_id)
        if held in self.held_pauses and lifting != held:
            return False
        await self._set_paused(session_id, None, also)
        self.kick()
        return True

    def stop_forged_turn(self, live: LiveSession, turn: Turn) -> None:
        """``turn``'s output opened one of XO's own message tags (plan W8):
        interrupt it at once, the turn only, off the event loop's handler."""
        self._spawn(self._stop_forged_turn(live, turn), f"storm-authority:{live.meta.id}")

    async def _stop_forged_turn(self, live: LiveSession, turn: Turn) -> None:
        async with live.lock:
            if live.facts.turn is turn and turn.stopped_by is None:
                live.interrupted_turn = turn.id
                await live.stop(by="forged_authority")

    def cut_turn(self, live: LiveSession, turn: Turn) -> None:
        """Its agent ended ``turn`` itself and its model went on in it
        (plan W5): interrupt it at once, the turn only, as "send now" does.
        It is recorded stopped by ``TURN_ENDED``. Background runs the
        runtime's interrupt would stop with it are spared, as "send now"
        spares them: the turn goes on, and comms still refuses its calls."""
        self._spawn(self._cut_turn(live, turn), f"storm-turn-ended:{live.meta.id}")

    async def _cut_turn(self, live: LiveSession, turn: Turn) -> None:
        async with live.lock:
            if live.facts.turn is not turn or turn.stopped_by is not None:
                return                          # it ended meanwhile, or a Stop is ending it
            count = _runs_an_interrupt_stops(live)
            if count:
                log.info("storm: session %s's agent went on after ending its turn; not interrupted, which would also "
                         "stop %d background run(s)", live.meta.id, count)
                return
            turn.stopped_by = TURN_ENDED
            live.interrupted_turn = turn.id
            await live.stop(by=None)

    async def _set_paused(self, session_id: str, reason: str | None, also: Callable[[Writes], None] | None) -> None:
        meta = await self.meta(session_id)

        def save(w: Writes) -> None:
            status, epoch = sessions_db.status_and_epoch(w, session_id)
            sessions_db.set_paused(w, session_id, reason, w.now)
            w.append("session", {"status": status, "reason": "paused" if reason else "resumed",
                                 **({"why": reason} if reason else {})}, **meta.ids.columns(epoch=epoch))
            if also is not None:
                also(w)
        # The in-memory pause changes with the write that records it (as a
        # session's facts do), so no admission pass slips between the two.
        before = self._paused.get(session_id)
        if reason is None:
            self._paused.pop(session_id, None)
        else:
            self._paused[session_id] = reason
        try:
            await self.write(save)
        except BaseException:
            if before is None:
                self._paused.pop(session_id, None)
            else:
                self._paused[session_id] = before
            raise
