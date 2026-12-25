"""One attached session: a runtime session (its CLI process), the pump that
records its events, the running turn, the calls held for the person and the
live sub-agents (ch 07 §2, §4, §6).

Every write goes through ``LiveSession.write``: one transaction,
compare-and-set on the epoch this process attached at (a write from a stale
process raises ``StaleEpoch`` and changes nothing), and the session's state
change, when there is one, in the same commit. A session's writes run one at
a time, and a fact a write records changes as that write starts
(``prepare``), so a state change never commits ahead of the event that
caused it.

The pump is the only reader of the runtime's events and never waits on an
operation (send, stop, update), so an operation can never deadlock it. What
it stores reaches the listeners after the commit (``Store.on_commit``); what
it doesn't store (deltas, bytes, progress, a sub-agent's own steps) goes to
the listeners at once, in the same order the pump handles them.

How a turn's end settles its wakes (one transaction with ``turn.finished``):

* it finished, failed for good, was stopped, or "send now" interrupted it:
  consumed;
* the engine ended it by closing the process (the server stopping): handed
  back with the resume note, as boot recovery does (ch 07 §9.3);
* it failed on a retryable error (overload, a 5xx) or because the CLI died:
  handed back with the note, and the session backs off (ch 07 §5.1).

A wake handed back ``MAX_REDELIVERIES`` times is dropped instead, and the
person is told why.

A turn ends at the agent's own ``no_reply_needed`` (plan W5). Comms records
that call (``comms.call {ends_turn}``) before the CLI has its result, and
from then on refuses the session's calls in that turn. Once the CLI has the
result (the root's next ``ToolFinished``), any further model output of the
root in that turn (words, thinking, a tool call) is the CLI asking its model
for more, as a connector notice once made it do: the turn is interrupted at
once, as a Stop's interrupt does, and recorded stopped by ``TURN_ENDED``. An
input added to the turn meanwhile reopens it: the model answers that.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from app.db.repositories import sessions as sessions_db
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm import composio, redact
from services.cowork_agent.storm.engine import records
from services.cowork_agent.storm.engine.ports import Writes
from services.cowork_agent.storm.engine.raw_turns import RawTurnLog, agent_split
from services.cowork_agent.storm.engine.records import StaleEpoch
from services.cowork_agent.storm.engine.session_calls import HeldCalls
from services.cowork_agent.storm.engine.session_host import EngineHost
from services.cowork_agent.storm.engine.session_pump import Pump
from services.cowork_agent.storm.engine.session_runs import SessionRuns, report_rows
from services.cowork_agent.storm.engine.session_state import (
    CLOSE_GRACE_S, CRASHED, STOP_CLOSE, Input, Meta, Turn, _Facts,
)
from services.cowork_agent.storm.engine.specs import with_session_token
from services.cowork_agent.storm.runs import records as run_records
from services.cowork_agent.storm.runs.live import LiveRuns
from services.cowork_agent.storm.store import RESUME_NOTE, StoreFailed, dropped_message

if TYPE_CHECKING:
    from services.cowork_agent.storm.engine.engine import Engine

# Also reached through this module.
from services.cowork_agent.storm.engine.session_calls import (  # noqa: F401
    HOST_ERROR, RELEASE_POLL_S, REPLIED_INSTEAD, WITHDRAWN_UNDECIDED,
)
from services.cowork_agent.storm.engine.session_host import _Launcher  # noqa: F401
from services.cowork_agent.storm.engine.session_pump import (  # noqa: F401
    GOES_ON, IDLE_MISSING, IDLE_MISSING_S, RETRYING, TURN_ENDED,
)
from services.cowork_agent.storm.engine.session_state import Ended, Held, Outcome  # noqa: F401

log = logging.getLogger(__name__)

#: How long a Stop (or "send now") gives the turn to end before the runtime
#: terminates the process group (ch 07 §7); also each sub-agent's stop.
STOP_GRACE_S = 10.0
#: A one-time grant's life (ch 07 §6).
GRANT_TTL_S = 30 * 60
#: Why an input a send failed on unexpectedly waits (the server log has the error).
SEND_BROKE = ("XO couldn't hand the input to the CLI (an unexpected error, in the server log); it is retried after "
              "a pause")


class LiveSession(HeldCalls, Pump, SessionRuns):
    def __init__(self, engine: "Engine", meta: Meta, runtime: c.Runtime, spec: c.SessionSpec, epoch: int,
                 native_id: str | None, pool: str, *, account: str | None = None,
                 session_token: str | None = None) -> None:
        self.engine = engine
        self.meta = meta
        self.runtime = runtime
        self.spec = spec
        self.opened_mode: c.PermissionMode | None = None
        self.epoch = epoch
        self.native_id = native_id
        self._native_input_possible = True   # legacy/imported ids have no proof of an empty native session
        self.pool = pool                     # pinned while this process lives (ch 07 §5.1)
        self.account = account               # the login it started on (``RuntimeInfo.account``), for the advisory
        self._session_token = session_token  # this epoch's comms token: into the process, never stored
        self.raw_turns = RawTurnLog(meta.id, agent_split(meta.agent))  # its CLI's raw output, per turn (ch 08 §4)
        self.session: c.Session | None = None
        self.facts = _Facts()
        self.pid: int | None = None
        self.attached_at = engine.clock.monotonic()
        self.close_reason: str | None = None
        self.recycle = False
        self.respawn = False                 # release at idle, restart on the updated spec
        self.pending_effort: c.Effort | None = None
        self.interrupting = False
        self.interrupted_turn: str | None = None    # the turn "send now" interrupted
        self.unsteered_turn: str | None = None      # the running turn its CLI didn't take a message into
        self.stale = False                   # fenced, or the store failed: nothing more is recorded
        self.backed_off = False              # its session backs off already for this process's failure
        self.took_input = False              # a wake reached this process (else its death is a failed start)
        self.dying = False                   # a send found the process gone (its end is not recorded yet)
        self.closed = asyncio.Event()
        self.live_runs = LiveRuns()          # what RunProgress says, until each run ends
        self.runs_sent_at: float | None = None   # monotonic: when its run aggregate last went out
        self._written_status: str | None = "starting"
        self._ended_turn: str | None = None
        self._sending: list[str] | None = None      # the wakes of the input being sent, for its turn.started
        self._last_end: records.TurnEnd | None = None    # what the last recorded turn end did with its wakes
        self._parked_ahead: set[str] = set()   # items parked before the process ends (shutdown)
        self._last_seq = 0                     # the runtime's last event seq: the envelope of what XO says for it
        self._pump: asyncio.Task | None = None
        self._policy: tuple | None = None
        self._lock = asyncio.Lock()          # the session's operations: send, stop, update, close
        self._writing = asyncio.Lock()       # its writes, one at a time

    # ── state ────────────────────────────────────────────────────────────

    def status(self) -> str:
        f = self.facts
        if f.closed:
            return "parked" if f.parked_on_close else "cold"
        if f.stopping:
            return "stopping"
        if f.starting:
            return "starting"
        if f.held:
            return "waiting_on_person"
        if f.turn is not None or f.runs or f.input is not None:
            return "running"
        return "warm"

    @property
    def idle(self) -> bool:
        """No running turn, nothing held, no live sub-agent (ch 07 §2), and
        the runtime has said the CLI is done with its input (``SessionIdle``)."""
        return self.status() == "warm" and not self.interrupting

    @property
    def between_turns(self) -> bool:
        """Its input is open, and no turn and no sub-agent runs: the CLI's own
        next turn is coming (a worker's end woke it). No input goes in
        meanwhile. While a worker still runs after the input's first result
        (a CLI may send no idle then) the session is busy but takes input,
        a new turn of its own, as before."""
        return self.facts.turn is None and self.facts.input is not None and not self.facts.runs

    @property
    def ended(self) -> bool:
        """The process is gone or going (its end may not be recorded yet)."""
        return self.facts.closed or self.dying or (
            self.session is not None and self.session.state in ("closing", "closed", "failed"))

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock

    def features(self) -> Mapping[str, c.FeatureSupport]:
        return self.runtime.features().features

    def held_items(self) -> list[str]:
        return [h.item_id for h in self.facts.held.values() if h.item_id]

    async def write(self, fn: Callable[[Writes], Any] | None = None, *, reason: str | None = None,
                    data: Mapping[str, Any] | None = None,
                    prepare: Callable[[], Callable[[], None] | None] | None = None) -> Any:
        """One transaction for this process: fenced on its epoch, with the
        session's new state (if it changed) in the same commit. ``prepare``
        changes the facts as this write starts and returns how to undo that
        if the write fails."""
        async with self._writing:
            undo = prepare() if prepare is not None else None
            status, before = self.status(), self._written_status
            ids, epoch = self.meta.ids, self.epoch
            extra = {**({"reason": reason} if reason else {}), **(data or {})}

            def run(w: Writes) -> Any:
                records.fence(w, ids.session_id, epoch)
                out = fn(w) if fn else None
                if status != before:
                    records.set_status(w, ids, status, epoch, extra)
                return out
            try:
                out = await self.engine.write(run)
            except BaseException:
                if undo is not None:
                    undo()
                raise
            self._written_status = status
            return out

    def _set(self, **changes: Any) -> Callable[[], None]:
        """A ``prepare`` that sets facts, undone if the write fails."""
        before = {k: getattr(self.facts, k) for k in changes}
        for key, value in changes.items():
            setattr(self.facts, key, value)

        def undo() -> None:
            for key, value in before.items():
                setattr(self.facts, key, value)
        return undo

    # ── attach and close ─────────────────────────────────────────────────

    async def attach(self) -> None:
        """Open the runtime session (resuming the CLI's own session when there
        is one) and start the pump. Raises ``RuntimeFailure``; the caller
        records it."""
        spec = self.spec
        if self.native_id and spec.persist:
            spec = replace(spec, resume=self.native_id, fork=False, fork_at=None)
        if composio.mounted(spec):          # its URL holds a token: filled here, never stored
            spec = await asyncio.to_thread(composio.filled, spec)
        if self._session_token is not None:
            spec = with_session_token(spec, self._session_token)
            redact.add_token(self._session_token)   # whatever echoes it is stored redacted (ch 02 §3.6)
        try:
            empty = bool(self.native_id and spec.persist and await self.engine.store.read(
                lambda conn: records.native_never_submitted(conn, self.meta.id, self.native_id)))
            try:
                self.opened_mode = spec.permissions.mode
                self.session = await self.runtime.open(spec, EngineHost(self), session_id=self.meta.id)
            except c.RuntimeFailure as exc:
                if exc.code != "session_not_found" or not empty or not spec.resume or spec.fork:
                    raise
                # open() has disposed of the failed process. Only an allocated
                # id with no send attempt may be replaced; the queued wakes stay.
                spec = replace(spec, resume=None, fork=False, fork_at=None)
                self.opened_mode = spec.permissions.mode
                self.session = await self.runtime.open(spec, EngineHost(self), session_id=self.meta.id)
        except BaseException:
            await self._released()          # no pump will run
            raise
        self.native_id = self.session.native_id
        fresh = not spec.resume and spec.persist
        self._native_input_possible = not (fresh or empty)
        self._pump = asyncio.create_task(self._run_pump(), name=f"storm-pump:{self.meta.id}")
        report = json.dumps(report_rows(self.session.report))
        native, pool = self.native_id, self.pool
        try:
            await self.write(lambda w: sessions_db.set_attached(
                w, self.meta.id, native_id=native, report=report, pool=pool),
                prepare=lambda: self._set(starting=False), reason="attached",
                data={"native_id": native, "pool": pool,
                      **({"native_input": "possibly_submitted" if self._native_input_possible else "never_submitted"}
                         if spec.persist else {})})
        except BaseException:
            await asyncio.shield(self.close("attach_failed"))    # never leave an unrecorded process running
            raise
        self.engine.index_row(self)
        self.engine.became_idle(self)

    async def close(self, reason: str) -> None:
        """Release the process (the session stays resumable) and wait until
        the pump has recorded the end. A turn this ends is handed back."""
        self.close_reason = self.close_reason or reason
        if self.session is None or self._pump is None:
            return                          # never attached: nothing runs
        await self.session.close(grace_s=CLOSE_GRACE_S)
        await self.closed.wait()

    # ── operations (the engine holds ``lock``) ───────────────────────────

    async def send(self, user_input: c.UserInput, wake_ids: list[str], *, told_lost: int = 0) -> str:
        """Send the input (a new turn, or into the running one where the
        runtime steers) and hand the wakes to that turn in one transaction.
        ``told_lost``: the lost runs the input told the agent of. The input
        opens before the send: the CLI may finish it before ``send`` returns."""
        assert self.session is not None
        if not self._native_input_possible:
            # Commit BEFORE crossing the CLI boundary. A lost acknowledgement
            # must remain ambiguous after a crash, even with zero stored turns.
            await self.write(lambda w: w.append("native.input", {
                "native_id": self.native_id,
                "native_input": "possibly_submitted"}, **self.meta.ids.columns(epoch=self.epoch)))
            self._native_input_possible = True
        opened = None
        if self.facts.input is None:
            opened = self.facts.input = Input()
            self.engine.became_busy(self)
        joined = self.facts.turn
        if joined is None:
            self.raw_turns.hold()           # the CLI's answer opens the turn this starts
        self._sending = list(wake_ids)
        try:
            turn_id = await self.session.send(user_input)
        except Exception as exc:
            # Any failure, not only the runtime's: an input left open holds the
            # session between turns, and nothing would ever admit it again.
            if opened is not None and self.facts.turn is None and not opened.resulted:
                try:                                                  # nothing reached the CLI: no input
                    await self.write(prepare=lambda: self._set(input=None) if self.facts.input is opened else None)
                except (StaleEpoch, StoreFailed) as undo_failed:
                    self._unrecorded(undo_failed)
                self._after_change()
            if isinstance(exc, c.RuntimeFailure):
                raise
            # Retried after a pause like a runtime's passing failure (ch 07 §5.1), never at once.
            log.exception("storm: sending to session %s failed unexpectedly", self.meta.id)
            raise c.RuntimeFailure("protocol", SEND_BROKE, retryable=True) from exc
        finally:
            self._sending = None
        self.took_input = True
        if joined is not None and joined is self.facts.turn and joined.ended != "cut":
            joined.ended = None             # an input added to a turn its agent had ended: the model answers it
        if self.facts.turn is None and turn_id != self._ended_turn:
            self._begin_turn(turn_id, user_input.origin)
        origin = user_input.origin

        def take(w: Writes) -> str:
            records.ensure_turn(w, self.meta.ids, turn_id, origin, self.epoch, wakes=wake_ids)
            # The turn may have ended (a crash right after the send) before this write.
            ended = self._last_end if self._last_end is not None and self._last_end.turn_id == turn_id else None
            state, dropped = records.take_wakes(w, wake_ids, turn_id, ended=ended, crash_note=RESUME_NOTE.format(
                step="it started", why=CRASHED))
            if told_lost:
                sessions_db.lower_runs_lost_untold(w, self.meta.id, told_lost)
            if dropped:
                w.append("session", {"status": self.status(), "reason": "input_dropped", "wakes_dropped": dropped,
                                     "error": dropped_message(CRASHED)}, **self.meta.ids.columns(epoch=self.epoch))
            return state
        if await self.write(take) == "handed_back":
            log.info("storm: session %s's turn %s ended before it took its input; the input is handed back",
                     self.meta.id, turn_id)
            self.engine.kick()
        return turn_id

    async def stop(self, *, by: str | None, grace_s: float | None = None) -> tuple[str | None, bool]:
        """End the running turn and the live sub-agents (ch 07 §7, ch 14
        §5.3): each sub-agent where the runtime stops them one by one, then
        the turn; with no turn running, the sub-agents alone (through the
        runtime's interrupt when it ends them all). ``by`` None is "send
        now": the turn only. A Stop lasts until its input ends (``stopping``
        → ``warm`` at the CLI's idle) or the CLI starts a turn of its own
        after it (``running``). Between an input's turns (no turn and no
        sub-agent running, the CLI's own coming) a Stop is the runtime's
        interrupt alone, and it must end the input: a CLI that isn't idle
        within the grace has its process closed. ``grace_s``: that grace
        (``STOP_GRACE_S`` unless given; a halt closes the process right
        after, so it waits less). Returns (the turn it stopped, whether it
        stopped anything)."""
        grace = STOP_GRACE_S if grace_s is None else grace_s
        turn, runs = self.facts.turn, sorted(self.facts.runs)
        gap = self.facts.input if by is not None and self.between_turns else None
        if self.session is None or self.ended or (turn is None and gap is None and (by is None or not runs)):
            return None, False
        features = self.features()
        if by is not None:
            if turn is not None:
                turn.stopped_by = by
            # The runs this Stop ends name who stopped them when their end comes.
            ending = runs if native(features, "runs.stop") or _behaviour(features, "interrupt") == STOPS_RUNS else []
            await self.write(lambda w: run_records.request_stop(w, self.meta.ids, ending, by=by, epoch=self.epoch),
                             prepare=lambda: self._set(stopping=True), reason="stop", data={"by": by})
        acted = False
        try:
            if by is not None and runs and native(features, "runs.stop"):
                await asyncio.gather(*(self._stop_run(run, grace) for run in runs))
                acted = True
            interrupt_ends = gap is not None or _behaviour(features, "interrupt") == STOPS_RUNS
            if turn is not None or (not acted and interrupt_ends):
                if native(features, "interrupt"):
                    self.interrupting = True
                    await self.session.interrupt(grace_s=grace)
                else:
                    self.close_reason = STOP_CLOSE
                    await self.session.close(grace_s=CLOSE_GRACE_S)
                acted = True
        finally:
            self.interrupting = False
            if self.facts.stopping and acted and turn is not None and self.facts.turn is turn:
                # The turn it stopped hasn't ended yet: the input's end clears
                # `stopping` (stopping → warm, never back to running), or, if
                # the turn never ends, the grace timer does.
                self.engine.run_later(f"stop-grace:{self.meta.id}", grace, lambda: self._stopping_over(turn))
            elif gap is not None and acted and self.facts.input is gap and not self.ended:
                self.engine.run_later(f"stop-input:{self.meta.id}", grace,
                                      lambda: self._input_stop_over(gap, by))
            elif self.facts.stopping and not (acted and self.facts.input is not None):
                with contextlib.suppress(StaleEpoch, StoreFailed):
                    await self.write(prepare=lambda: self._set(stopping=False))
            # The turn may have ended while this ran: re-admit and release as its end would.
            self._after_change()
            self.engine.kick()
        return (turn.id if turn else None), acted

    async def _input_stop_over(self, stopped: Input, by: str) -> None:
        """A Stop between an input's turns that the CLI hasn't ended within
        the grace (no idle after its own stop, or it ran its turn anyway):
        closing the process ends the input, and a turn that ends with it is
        stopped by ``by``."""
        async with self._lock:
            if self.facts.input is not stopped or self.ended or self.session is None:
                return
            if self.facts.turn is not None:
                self.facts.turn.stopped_by = by
            self.close_reason = STOP_CLOSE
            await self.session.close(grace_s=CLOSE_GRACE_S)

    async def _stopping_over(self, turn: Turn) -> None:
        """A stopped turn that is still running after the grace: it is
        running again, as the record says."""
        if self.facts.stopping and self.facts.turn is turn and not self.ended:
            with contextlib.suppress(StaleEpoch, StoreFailed):
                await self.write(prepare=lambda: self._set(stopping=False))

    async def _stop_run(self, run: str, grace_s: float | None = None) -> None:
        """``stop_run`` is confirmed only by the run's end event; a runtime
        that doesn't answer in time can't hold the Stop up."""
        assert self.session is not None
        try:
            await asyncio.wait_for(self.session.stop_run(run), STOP_GRACE_S if grace_s is None else grace_s)
        except (c.RuntimeFailure, asyncio.TimeoutError) as exc:
            log.warning("storm: stopping sub-agent %s of session %s failed (%s); its end event, if it comes, still "
                        "closes it", run, self.meta.id, getattr(exc, "message", None) or type(exc).__name__)

    async def stop_run(self, run: str, *, by: str) -> bool:
        """Stop one sub-agent at once (ch 14 §4.3; the Undo is the UI's,
        sedc 09 #1): the request is recorded, then sent; only the run's own
        end event confirms it. False when it isn't working in this process."""
        if self.session is None or self.ended or run not in self.facts.runs:
            return False
        await self.write(lambda w: run_records.request_stop(w, self.meta.ids, [run], by=by, epoch=self.epoch))
        await self._stop_run(run)
        return True

    async def stop_runs(self, runs: Sequence[str], *, by: str) -> list[str]:
        """Stop several sub-agents at once (ch 14 §4.3, "stop all"): one
        write records every request, then the stops go out together, so a
        slow CLI holds the session for one grace, not one per run. Returns
        the runs a stop was sent to (those working in this process)."""
        working = [r for r in runs if r in self.facts.runs]
        if self.session is None or self.ended or not working:
            return []
        await self.write(lambda w: run_records.request_stop(w, self.meta.ids, working, by=by, epoch=self.epoch))
        await asyncio.gather(*(self._stop_run(r) for r in working))
        return working

    async def update(self, **changes: Any) -> c.SupportReport:
        assert self.session is not None
        return await self.session.update(**changes)

    # ── held calls (from the Host) ───────────────────────────────────────

    def _after_change(self) -> None:
        if self.idle:
            self.engine.became_idle(self)


#: An ``interrupt`` that also ends every live sub-agent (the feature list's word).
STOPS_RUNS = "stops_runs"


def native(features: Mapping[str, c.FeatureSupport], key: str) -> bool:
    entry = features.get(key)
    return entry is not None and entry.support in ("native", "emulated")


def _behaviour(features: Mapping[str, c.FeatureSupport], key: str) -> str | None:
    entry = features.get(key)
    return entry.behaviour if entry is not None else None
