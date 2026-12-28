"""The pump: reads the runtime's events, records them, and settles a turn's wakes when it ends.

Part of ``LiveSession`` (``engine.session``), which holds the state and writes.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Callable

from app.agents.shared import contract as c
from app.core import redact
from app.services.engine.forged_tags import EnvelopeScanner
from app.services.engine import records
from app.services.engine.ports import Writes, iso
from app.services.engine.records import StaleEpoch, TurnEnd
from app.services.engine.session_state import CRASHED, STOP_CLOSE, Input, Outcome, Turn
from app.services.engine.subagents import records as run_records
from app.db.repositories.wakes import RESUME_NOTE, dropped_message
from app.db import StoreFailed
from app.services.engine.recovery import RESTARTED
from app.utils.timestamps import now_iso

log = logging.getLogger(__name__)

RETRYING = "because the model's service failed ({code}); it is retried after a pause"
#: Who stops a turn its agent had ended itself when the model goes on in it
#: (``turn.stopped {by}``).
TURN_ENDED = "turn_ended"
#: The safety net for a runtime that misses a ``SessionIdle`` (the contract
#: requires one; conformance checks it): an input open with no turn, no live
#: sub-agent and no event from the CLI for this long is ended as if the CLI
#: had said idle. A real gap is never this quiet: between a worker's end and
#: the CLI's own turn there is only the API's time to start its answer, and a
#: retry is itself an event.
IDLE_MISSING_S = 120.0
IDLE_MISSING = "The CLI didn't report it was idle; XO ended the input after {s:g} s."
#: What the model going on in a turn it ended looks like (the root's own).
GOES_ON = (c.TextDelta, c.ThinkingDelta, c.ToolStarted)


def _peak_rss_bytes(pid: int) -> int | None:
    """A process's peak resident memory (``VmHWM``), or None once it's gone."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


class Pump:
    """The only reader of the runtime's events: records them and settles each turn's end."""

    def _begin_turn(self, turn_id: str, origin: str) -> None:
        self.facts.turn = Turn(id=turn_id, origin=origin, started=self.engine.clock.monotonic())
        if self.facts.input is None:
            self.facts.input = Input()      # a turn the CLI started on its own: it ends at its idle too
        self.facts.input.resulted = False
        self.facts.stopping = False         # a turn after a Stop is new work: it runs, as the record says
        self.raw_turns.begin(turn_id)
        self.engine.became_busy(self)

    def ended_itself(self, turn_id: str | None) -> None:
        """Comms recorded the agent's own call that ends its turn
        (``comms.call {ends_turn}``), before the CLI has the result: the
        running turn is over for comms (``turn_over``), and the model's
        later output in it is cut off (``_after_end``). A call recorded with
        no turn (none was stored yet) belongs to the one running here."""
        turn = self.facts.turn
        if turn is not None and turn.ended is None and turn_id in (None, turn.id):
            turn.ended = "called"

    @property
    def turn_over(self) -> bool:
        """Its agent ended its running turn, or its output imitated XO: comms
        refuses its calls until the next."""
        turn = self.facts.turn
        return turn is not None and (turn.ended is not None or turn.forged)

    def _after_end(self, turn: Turn, ev: c.Event) -> None:
        """A root event of a turn its agent ended. The CLI hands the ending
        call's result back to the model (its next ``ToolFinished``); any
        output after that is cut off at once, from a task of the engine's:
        the pump never waits on an operation."""
        if turn.ended == "called" and isinstance(ev, c.ToolFinished):
            turn.ended = "returned"
        elif turn.ended == "returned" and isinstance(ev, GOES_ON):
            turn.ended = "cut"
            self.engine.cut_turn(self, turn)

    async def _run_pump(self) -> None:
        assert self.session is not None
        try:
            async for event in self.session.events():
                if self.stale:
                    continue                # drained, never recorded
                try:
                    await self._handle(event)
                    self._watch_idle()
                except StaleEpoch as exc:
                    log.warning("storm: dropped an event from a stale process (%s): %s; closing it",
                                exc, type(event).__name__)
                    self.stale = True
                    self.engine.fenced(self)
                except StoreFailed as exc:
                    # Nothing it does can be recorded: stop it, so boot recovery's
                    # rules apply to what it was doing.
                    log.error("storm: the store failed recording session %s (%s); closing its process",
                              self.meta.id, exc.message)
                    self.stale = True
                    self.engine.unusable(self)
                except Exception:  # noqa: BLE001 - one event's failure must not stop the session's record
                    log.exception("storm: recording %s for session %s failed", type(event).__name__, self.meta.id)
        finally:
            if not self.facts.closed:   # ended without a recorded SessionClosed
                self.facts.closed = True
                self.engine.session_closed(self, unexpected=False)
            try:
                await self._released()
            finally:
                self.closed.set()

    async def _released(self) -> None:
        """The process is gone: its raw output is written (redacted, so its
        token is still known), then its token is forgotten, whatever the
        writing did."""
        try:
            await self.raw_turns.close()
        finally:
            if self._session_token is not None:
                redact.drop_token(self._session_token)

    async def _scan_output(self, turn: Turn, ev: c.TextDelta | c.TextDone) -> None:
        """The root turn's text opened one of XO's own message tags (plan
        W8): comms refuses the turn's calls from here on (``turn_over``),
        the engine interrupts it, and an ``authority.forged`` event keeps
        the tag's name for the founder's item. A block's deltas are scanned
        as they come; its whole text again when it is done, for a runtime
        that sends no deltas."""
        if ev.block_id != turn.output_block or isinstance(ev, c.TextDone):
            turn.output_block, turn.output_scan = ev.block_id, EnvelopeScanner()
        tag = turn.output_scan.feed(ev.delta if isinstance(ev, c.TextDelta) else ev.text)
        if tag is None:
            return
        turn.forged = True                  # before the interrupt is scheduled: no call of it gets through
        self.engine.stop_forged_turn(self, turn)
        await self.write(lambda w: w.append("authority.forged", {"tag": tag},
                                            **self.meta.ids.columns(turn_id=turn.id, epoch=self.epoch)))

    async def _handle(self, ev: c.Event) -> None:
        f, turn = self.facts, self.facts.turn
        self._last_seq = ev.seq
        if turn is not None and ev.turn_id == turn.id and turn.first_token is None and isinstance(
                ev, (c.TextDelta, c.ThinkingDelta, c.ToolStarted, c.ToolInputDelta)):
            turn.first_token = self.engine.clock.monotonic()
            self.engine.first_token(turn)
        streamed = c.streamed_id(ev) if turn is not None and ev.turn_id == turn.id and ev.run is None else None
        if streamed is not None:
            turn.began.setdefault(streamed, self.engine.stored_seq)
        if turn is not None and turn.ended is not None and ev.turn_id == turn.id and ev.run is None:
            self._after_end(turn, ev)
        if turn is not None and not turn.forged and ev.turn_id == turn.id and ev.run is None and isinstance(
                ev, (c.TextDelta, c.TextDone)):
            await self._scan_output(turn, ev)
        if isinstance(ev, c.TurnStarted):
            # One the engine's send started can be heard before send returns: it carries that input's wakes.
            wakes = self._sending if turn is None and ev.origin != "injected" else None
            if turn is None or turn.id != ev.turn_id:
                self._begin_turn(ev.turn_id, ev.origin)
            await self.write(lambda w: records.ensure_turn(w, self.meta.ids, ev.turn_id, ev.origin, self.epoch,
                                                           wakes=wakes))
            if turn is None:
                self.engine.kick()          # a wake held back between the input's turns applies to this one
        elif isinstance(ev, c.TurnFinished):
            await self._turn_finished(ev)
        elif isinstance(ev, c.SessionClosed):
            await self._session_closed(ev)
        elif isinstance(ev, c.SessionIdle):
            await self._idle(ev)
        elif isinstance(ev, c.RunStarted):
            self.engine.became_busy(self)
            waiting = False

            def begin() -> Callable[[], None]:
                nonlocal waiting
                waiting = ev.run in self._waiting_runs()     # its call reached the host first
                f.snapshot_runs.discard(ev.run)
                # The turn's own: not in the background, and started by the turn or by one of its own runs
                # (a background sub-agent's shell outlives the turn, though its CLI calls it foreground).
                parent = ev.info.parent_run_id
                own = not ev.info.background and (parent is None or parent in f.foreground_runs)
                return self._set(runs=f.runs | {ev.run},
                                 foreground_runs=f.foreground_runs | {ev.run} if own else f.foreground_runs,
                                 hidden_runs=f.hidden_runs | {ev.run} if ev.info.hidden else f.hidden_runs)
            stored = await self.write(lambda w: run_records.started(
                w, self.meta.ids, ev.info, turn_id=ev.turn_id, epoch=self.epoch, native_id=self.native_id,
                waiting=waiting), prepare=begin)
            if stored is not None:
                self.live_runs.live.add(ev.run)
                self.engine.runs_changed(self)
        elif isinstance(ev, c.RunFinished):
            progress = self.live_runs.progress.get(ev.run)
            f.ended_runs.add(ev.run)
            f.snapshot_runs.discard(ev.run)
            ending = self.ended             # the runtime ends its live runs with its process (ch 14 §5.3)
            state = await self.write(lambda w: run_records.finished(w, self.meta.ids, ev, epoch=self.epoch,
                                                                    progress=progress, process_ended=ending),
                                     prepare=lambda: self._set(runs=f.runs - {ev.run},
                                                               foreground_runs=f.foreground_runs - {ev.run},
                                                               hidden_runs=f.hidden_runs - {ev.run}))
            self.live_runs.ended(ev.run)
            if state is not None:
                self.engine.runs_changed(self)
            self._after_change()
        elif isinstance(ev, (c.PermissionResolved, c.QuestionAnswered)) and ev.request_id in f.held:
            # Resolved without our answer: the CLI withdrew the call.
            held = f.held[ev.request_id]

            def withdrawn(w: Writes) -> None:
                if held.item_id:
                    self.engine.desk.withdraw(w, held.item_id, "withdrawn")
                if ev.run is None:
                    records.step(w, self.meta.ids, ev, self.epoch)
            await self.settle(held, withdrawn)
        elif type(ev) in records.STEP_TYPES and ev.run is None:
            if turn is not None and ev.turn_id == turn.id:
                turn.steps += isinstance(ev, records.COUNTED_STEPS)
                if isinstance(ev, c.ToolStarted):
                    turn.tool_calls += 1
                    turn.last_title = ev.title
                elif isinstance(ev, c.Error):
                    turn.error_code = ev.code
                    if ev.retryable and not ev.fatal:
                        turn.retryable = ev
                    elif ev.code == "process_died":
                        turn.crashed = True
            began = turn.began.pop(streamed) if streamed is not None else None
            await self.write(lambda w: records.step(w, self.meta.ids, ev, self.epoch, began_seq=began))
            if isinstance(ev, c.Notice) and ev.code == "credentials_changed":
                await self.engine.credentials_changed(self)
        else:
            if isinstance(ev, c.Usage) and turn is not None and ev.run is None and ev.turn_id == turn.id:
                turn.usage = ev.usage           # the root turn's own; a sub-agent's tokens are its run's
            elif isinstance(ev, c.RateLimit):
                if turn is not None:
                    turn.rate_limit = {"status": ev.status, "window": ev.window, "resets_at": ev.resets_at,
                                       "utilization": ev.utilization, "overage": ev.overage}
                await self.engine.rate_limit(self, ev)
            elif isinstance(ev, c.RunProgress):
                if ev.background and ev.run in f.foreground_runs:
                    # No longer the turn's own: "now" must confirm it (counted even if the write fails),
                    # and its row says so, once.
                    f.foreground_runs.discard(ev.run)
                    await self.write(lambda w: run_records.backgrounded(w, self.meta.ids, ev.run, epoch=self.epoch))
                if self.live_runs.progressed(ev, iso(self.engine.clock.time())):
                    self.engine.runs_changed(self)
            elif isinstance(ev, c.RunSnapshot):
                # The CLI's list of what runs now. It can lag: a run that ended here is never revived
                # by it (no second end would come, and the session would stay running for good, live
                # run 4). A run known only from snapshots ends when a snapshot no longer lists it.
                listed = {r.run_id for r in ev.live if r.state in ("running", "waiting")}
                learned = listed - f.runs - f.ended_runs
                gone = f.snapshot_runs - listed
                if learned or gone:
                    f.runs = (f.runs - gone) | learned
                    f.snapshot_runs = (f.snapshot_runs - gone) | learned
                    for run in gone:
                        self.live_runs.ended(run)
                    if gone and await self.write(lambda w: run_records.gone(w, self.meta.ids, gone, epoch=self.epoch)):
                        self.engine.runs_changed(self)
                    if learned:
                        self.engine.became_busy(self)
                    self.engine.reconcile_runs(self)       # the store learns them, or their end, from the CLI's files
                    self._after_change()
            self.engine.ephemeral(ev, self.epoch)

    async def _idle(self, ev: c.SessionIdle) -> None:
        """The runtime says the CLI has nothing left to do: the open input
        ends, its state is recorded, and only then do the listeners hear it
        (the reply gate runs at it, ch 11 §5). An idle before the input's
        last turn ended (a late or repeated one) ends nothing and isn't
        passed on."""
        self.engine.reconcile_runs(self)
        ended = False

        def end() -> Callable[[], None] | None:
            nonlocal ended
            which = self.facts.input
            ended = which is not None and which.resulted and self.facts.turn is None
            return self._set(input=None, stopping=False) if ended else None
        if self.facts.input is None or not self.facts.input.resulted:
            return
        await self.write(prepare=end)
        if ended:
            self.engine.ephemeral(ev, self.epoch)
            self._after_change()
            self.engine.kick()

    def _unrecorded(self, exc: StaleEpoch | StoreFailed) -> None:
        """A write of this process failed outside the pump: as in the pump,
        a stale process is closed, and a store failure closes it and holds
        the session until the store settles it (``Engine.unusable``)."""
        self.stale = True
        if isinstance(exc, StoreFailed):
            log.error("storm: the store failed recording session %s (%s); closing its process", self.meta.id,
                      exc.message)
            self.engine.unusable(self)
        else:
            log.warning("storm: session %s's process is stale (%s); closing it", self.meta.id, exc)
            self.engine.fenced(self)

    def _watch_idle(self) -> None:
        """After each event: an input waiting between turns arms the safety
        net (``IDLE_MISSING_S``), each new event arming it again."""
        if self.between_turns and not self.facts.held and not self.ended:
            which = self.facts.input
            self.engine.run_later(f"idle-missing:{self.meta.id}", IDLE_MISSING_S, lambda: self._idle_missing(which))

    async def _idle_missing(self, which: Input) -> None:
        """No event since the net was armed: the input ends as at an idle,
        and a ``Notice`` says so. Nothing happens if a turn or a sub-agent
        runs, a call is held, or the input is another by now."""
        ended = False

        def end() -> Callable[[], None] | None:
            nonlocal ended
            ended = self.facts.input is which and self.between_turns and not self.facts.held
            return self._set(input=None, stopping=False) if ended else None
        notice = c.Notice(session=self.meta.id, native_id=self.native_id, ts=now_iso(), seq=self._last_seq,
                          code="idle_missing", message=IDLE_MISSING.format(s=IDLE_MISSING_S))
        if self.ended or self.stale or self.facts.input is not which:
            return
        try:
            await self.write(lambda w: records.step(w, self.meta.ids, notice, self.epoch) if ended else None,
                             prepare=end)
        except (StaleEpoch, StoreFailed) as exc:
            self._unrecorded(exc)
            return
        if ended:
            log.warning("storm: session %s's CLI never said idle; its input ended after %g s", self.meta.id,
                        IDLE_MISSING_S)
            self.engine.ephemeral(c.SessionIdle(session=self.meta.id, native_id=self.native_id, ts=notice.ts,
                                                seq=self._last_seq), self.epoch)
            self._after_change()
            self.engine.kick()

    def _outcome(self, ev: c.TurnFinished, turn: Turn) -> tuple[str, Outcome, str | None]:
        """The turn's status, what becomes of its wakes, and the resume note
        when they are handed back. A crash is the runtime's explicit
        ``Error(process_died)`` for the turn, never inferred from the order
        of events."""
        if ev.status == "completed":
            return "finished", "completed", None
        if turn.stopped_by:                                         # however the runtime ended it
            return "stopped", "consumed", None
        if ev.status == "interrupted":
            if self.close_reason not in (None, STOP_CLOSE):
                return "interrupted", "handed_back", RESTARTED      # the engine closed it (the server stopping)
            return "interrupted", "consumed", None
        if ev.status == "failed" and turn.retryable is not None:
            return "failed", "retry", RETRYING.format(code=turn.retryable.code)
        if ev.status == "failed" and turn.crashed and self.close_reason is None:
            return "failed", "retry", CRASHED                      # the CLI died mid-turn
        return "failed", "consumed", None

    async def _turn_finished(self, ev: c.TurnFinished) -> None:
        clock = self.engine.clock
        turn = self.facts.turn if self.facts.turn and self.facts.turn.id == ev.turn_id else \
            Turn(id=ev.turn_id, origin="injected", started=clock.monotonic())
        status, outcome, why = self._outcome(ev, turn)
        if why == CRASHED and turn.first_token is None and self._ended_turn is None:
            self.took_input = False         # it died on its first message without a word: a failed start
        peak = await asyncio.to_thread(_peak_rss_bytes, self.pid) if self.pid else None
        end = TurnEnd(
            turn_id=ev.turn_id, status=status, stop_reason=ev.status,
            error_class=turn.error_code or (ev.status if status == "failed" else None),
            error=None if status == "stopped" else ev.error,
            usage=ev.usage or turn.usage, wall_ms=int((clock.monotonic() - turn.started) * 1000),
            wait_person_ms=turn.waiting_ms, steps=turn.steps, tool_calls=turn.tool_calls,
            peak_rss_kb=peak // 1024 if peak else None, rate_limit=turn.rate_limit,
            stopped_by=turn.stopped_by if status == "stopped" else None, last_step=turn.last_title,
            hand_back=RESUME_NOTE.format(step=f"“{turn.last_title}”" if turn.last_title else "it started",
                                         why=why) if why else None, counts=outcome == "retry")
        self.engine.advisory.record_turn(self.meta.id, end.usage, agent=self.meta.agent, account=self.account)

        def ended() -> Callable[[], None]:
            self._ended_turn = ev.turn_id
            self._last_end = end
            # The input, and a Stop with it, goes on until the CLI's idle.
            which = self.facts.input or Input()
            was, undo = which.resulted, self._set(turn=None, input=which)
            which.resulted = True

            def back() -> None:
                undo()
                which.resulted = was
            return back

        def finish(w: Writes) -> tuple[dict[str, int], list[str]]:
            records.ensure_turn(w, self.meta.ids, ev.turn_id, turn.origin, self.epoch)
            dropped = records.finish_turn(w, self.meta.ids, end, self.epoch)
            if dropped:
                w.append("session", {"status": self.status(), "reason": "input_dropped", "wakes_dropped": dropped,
                                     "error": dropped_message(why or "the same way")},
                         **self.meta.ids.columns(epoch=self.epoch))
            return records.usage_totals(w, self.meta.id), dropped
        totals, _dropped = await self.write(finish, prepare=ended)
        self.engine.index_row(self, totals)
        await self.engine.turn_ended(self, outcome, turn.retryable)

    async def _session_closed(self, ev: c.SessionClosed) -> None:
        """The process is gone. A call still held dies with it and is parked:
        the person's decision comes back as a grant and a wake (ch 07 §6)."""
        items: list[str] = []
        had_runs = bool(self.live_runs.live)

        def gone() -> None:
            f = self.facts
            items.extend(h.item_id for h in f.held.values() if h.item_id)
            f.held.clear()
            f.turn, f.input, f.closed, f.stopping, f.parked_on_close = None, None, True, False, bool(items)
            f.runs, f.foreground_runs, f.hidden_runs = set(), set(), set()
            self.live_runs.clear()

        def park(w: Writes) -> None:
            for item in items:
                if item not in self._parked_ahead:
                    self.engine.park_item(w, self.meta.id, item, "process_ended")
            # The runtime ends the runs it knows with the process; any other
            # still working (found on disk) ended unseen.
            run_records.lose(w, now=w.now, session_id=self.meta.id, before_epoch=self.epoch + 1)
        try:
            await self.write(park, prepare=gone, reason=self.close_reason or ev.reason,
                             data={"exit_code": ev.exit_code})
        finally:
            self.engine.session_closed(self, unexpected=self.close_reason is None)
            if had_runs:
                self.engine.runs_changed(self)
