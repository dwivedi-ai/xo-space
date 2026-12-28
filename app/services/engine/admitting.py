"""Admission: which queued wakes start or join a turn now, and starting the process they need.

What goes next is decided in ``admission``; this carries it out, and holds a
session back after a failed start. Part of ``Engine`` (``engine.engine``), which holds the state and starts everything.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import random
import secrets
from dataclasses import dataclass
from typing import Any, Mapping

from app.db.repositories import sessions as sessions_db, turns as turns_db
from app.agents.shared import contract as c
from app.services.engine import admission, records
from app.services.engine.admission import Candidate, Pool, Wait
from app.services.engine.common import _epoch_of
from app.services.engine.model import founder_hold
from app.services.engine.pools import pool_id
from app.services.engine.ports import Writes, iso
from app.services.engine.session import STOP_CLOSE, LiveSession, Meta
from app.services.engine.specs import spec_from_json, token_digest, wants_session_token
from app.services.engine.turn_input import (
    _admit,
    _image_types,
    _input,
    _new_person_message,
    _runs_an_interrupt_stops,
    _runtime_needs,
    _steers,
)
from app.services.engine.views import BUSY_STATES
from app.db.repositories.wakes import scrub
from app.utils.timestamps import parse_ts

log = logging.getLogger(__name__)

#: Retry backoff: the first delay, the longest, and the jitter around each.
RETRY_FIRST_S = 1.0
RETRY_MAX_S = 60.0
RETRY_JITTER = 0.2
#: The ``session`` event's reason when a "send now" joins the turn instead
#: (it would stop background runs it wasn't confirmed for, §0.68).
NOW_BECAME_ADD = "now_became_add"
#: A comms token's random bytes (ch 12 §2.2).
TOKEN_BYTES = 32
#: Consecutive failed starts (a process that dies before it takes its wake,
#: or a retryable failure to open) before the session waits for the person,
#: like a start that fails for good. A bound on a retry loop, not a cap.
MAX_FAILED_STARTS = 5
#: How long a new turn waits for each of its notes (``ports.TurnNote``): a
#: read of a small log, so this only bounds a stuck disk.
NOTE_WAIT_S = 2.0


@dataclass
class _Backoff:
    not_before: float                    # monotonic; inf: until the person's next message
    delay: float
    why: str
    failed_starts: int = 0


class Admitting:
    """Admission, a session's start, and the wait after a failed one."""

    def kick(self) -> None:
        self._wakeup.set()

    async def _admission_loop(self) -> None:
        while True:
            await self._wakeup.wait()
            self._wakeup.clear()
            try:
                await self._admission_pass()
            except Exception:  # noqa: BLE001 - one failed pass must not stop admission
                log.exception("storm: an admission pass failed")

    async def _admission_pass(self) -> None:
        now_s = self.clock.time()

        read_holds = self._read_holds()

        def read(conn) -> tuple[list, dict, set[str]]:
            return (sessions_db.admission_candidates(conn),
                    read_holds(conn),
                    # The person's own new message runs a session that waits on a decision: they are here.
                    {r[0] for r in sessions_db.sessions_with_new_person_message(conn)})
        rows, holds, person_waiting = await self.store.read(read)
        self._forget_unparked(holds)
        held_for_decision: set[str] = set()
        for session_id, (_items, expires) in holds.items():
            if session_id in person_waiting:
                continue
            held_for_decision.add(session_id)
            if (until := parse_ts(expires)) is not None:      # its expiry lets the session go
                self._timer(f"decision:{session_id}", max(0.0, until.timestamp() - now_s), self.kick)
        ready: dict[str, dict[str, Any]] = {}
        for session_id, priority, oldest, has_now, has_add in rows:
            entry = ready.setdefault(session_id, {"rank": admission.LOWEST_RANK, "oldest": oldest, "now": False,
                                                  "add": False, "later": None})
            entry["rank"] = min(entry["rank"], admission.effective_rank(priority, oldest, now_s))
            entry["oldest"] = min(entry["oldest"], oldest)
            entry["now"] |= bool(has_now)
            entry["add"] |= bool(has_add)
            if priority == "later":
                entry["later"] = oldest
        wanted = [s for s in ready if s not in self._survivors and s not in self._admitting
                  and s not in self._paused and s not in held_for_decision and s not in self._store_failed
                  and self._ready(s)]
        metas = await self._load_metas(wanted)
        current: dict[str, str] = {}            # agent → its current pool, read once a pass
        pools: dict[str, Pool] = {}             # each pool as it stands, computed once a pass

        async def current_pool(agent: str) -> str:
            if agent not in current:
                current[agent] = await self._current_pool(agent)
            return current[agent]

        async def pool_of(pid: str) -> Pool:
            if pid not in pools:
                pools[pid] = await self._refresh_pool(pid)
            return pools[pid]
        candidates = [(Candidate(s, ready[s]["rank"], ready[s]["oldest"], metas[s].project), ready[s], metas[s])
                      for s in wanted]
        by_id = {cand.session_id: (entry, meta) for cand, entry, meta in candidates}
        for cand in admission.fair_order(cand for cand, _, _ in candidates):
            entry, meta = by_id[cand.session_id]
            live = self._live.get(cand.session_id)
            if (hold := self.held(meta)) is not None:
                # The founder's stop or pause: nothing starts, steers or interrupts. The halt that came with
                # it ends a process; a cold session waits, saying why.
                if live is None:
                    said = founder_hold(hold)
                    await self._wait(cand.session_id, Wait("founder", hold.until, None, said, said))
                continue
            if live is None and (lack := self._unavailable.get(meta.agent)) is not None:
                self._recheck_runtime(meta.agent)
                await self._wait(cand.session_id, Wait("runtime", None, None, lack[1], lack[1]))
                continue
            pool = await pool_of(live.pool if live is not None else await current_pool(meta.agent))
            if not pool.admits(cand.rank) and pool.state == "warn" and (born := parse_ts(entry["later"])):
                # Held back as `later`: look again when it ages into `next`.
                self._timer(f"aging:{cand.session_id}", admission.AGING_S - (now_s - born.timestamp()), self.kick)
            if live is not None:
                self._admit_live(live, entry, cand, pool)
                continue
            if not pool.admits(cand.rank):
                await self._wait(cand.session_id, pool.wait())
                continue
            if self._starting >= admission.MAX_STARTING:
                continue
            wait = self._next_spawn - self.clock.monotonic()
            if wait > 0:
                self._timer("spawn", wait, self.kick)
                continue
            self._next_spawn = self.clock.monotonic() + admission.SPAWN_INTERVAL_S
            self._starting += 1
            self._admit(cand.session_id, starting=True)

    def _admit_live(self, live: LiveSession, entry: Mapping[str, Any], cand: Candidate, pool: Pool) -> None:
        """A wake for a session with a process. While a turn runs, ``now``
        interrupts it and ``add`` joins it where the runtime steers (ch 07
        §4.2); everything else waits for the input's end. Between an input's
        turns (a worker's end has woken the CLI's own, no sub-agent left)
        there is no turn to join or interrupt yet: all of it waits, ``add``
        and ``now`` for that turn. With no turn but a live sub-agent, a wake
        starts a turn of its own, as with no input open. Nothing joins a
        turn whose pool is closed or held by the paid gate (its halt is
        coming, if the gate holds it).

        An idle process whose pool is closed or paid can't take the wake until
        a reset or the person's choice, and a new login only reaches it at a
        turn boundary (ch 07 §8), which a closed pool never starts: it is
        released now, as its idle release would later. The session then waits
        cold like any other, saying why, and starts in the current account's
        pool, so a reconnect runs it at once (§0.94)."""
        if live.facts.starting or live.facts.stopping or live.ended or live.between_turns:
            return                  # its end (or the CLI's next turn), when it comes, admits again
        if live.facts.turn is not None:
            if entry["now"] and live.interrupted_turn != live.facts.turn.id and live.meta.id not in self._admitting:
                self._admitting.add(live.meta.id)
                task = self._spawn(self._interrupt_for_now(live), f"storm-admit-now:{live.meta.id}")
                task.add_done_callback(lambda _t: self._admitted(live.meta.id, False))
            elif (entry["add"] and _steers(live) and live.unsteered_turn != live.facts.turn.id
                  and pool.state not in admission.HOLDS):
                self._admit(live.meta.id)
            return
        if pool.admits(cand.rank):
            self._admit(live.meta.id)
        elif pool.state in admission.HOLDS and live.idle:
            self._admitting.add(live.meta.id)          # the next pass sees it cold
            task = self._spawn(self._release(live, "idle"), f"storm-release:{live.meta.id}")
            task.add_done_callback(lambda _t: self._admitted(live.meta.id, False))

    def _admit(self, session_id: str, *, starting: bool = False) -> None:
        self._admitting.add(session_id)
        self._queued.pop(session_id, None)
        task = self._spawn(self._run_admission(session_id), f"storm-admit:{session_id}")
        task.add_done_callback(lambda _t: self._admitted(session_id, starting))

    def _admitted(self, session_id: str, starting: bool) -> None:
        self._admitting.discard(session_id)
        if starting:
            self._starting -= 1
        self.kick()

    async def _run_admission(self, session_id: str) -> None:
        live = self._live.get(session_id)
        attached = live is None             # a start runs the checks before its process opens
        if attached:
            live = await self._attach(session_id)
            if live is None:
                return
        async with live.lock:
            if live.ended or live.between_turns:
                return              # the CLI's next turn or the input's end admits again
            steering = live.facts.turn.id if live.facts.turn is not None else None
            if steering is not None and live.unsteered_turn == steering:
                return              # its CLI didn't take a message into this turn: the turn's end admits
            wakes, untold = await self.store.read(lambda conn: (
                sessions_db.queued_wakes(conn, session_id), sessions_db.runs_lost_untold(conn, session_id)))
            if steering is not None:
                wakes = [w for w in wakes if json.loads(w[2]).get("delivery") == "add"]
            if not wakes:
                return
            if any(_new_person_message(w) for w in wakes) and not await self._person_moved_on(live):
                return
            if steering is None and not attached:
                await self._before_turn(live.meta, live.spec)
            notes = () if steering is not None else await self._turn_notes(live.meta, live.spec)
            # The pump doesn't take the lock: a worker's end (the gap) or the
            # CLI's own turn may have come during the awaits above. Nothing is
            # sent on a stale look (no `add` filter, no check before a turn);
            # that change admits again (`_admitted` kicks a new pass).
            if live.ended or live.between_turns or (live.facts.turn.id if live.facts.turn else None) != steering:
                return
            if live.idle and (live.respawn or live.recycle):
                return                  # closing this process admits the queued input again
            if self.held(live.meta) is not None or self._compute(live.pool).state in admission.HOLDS:
                # The founder stopped or paused it, or its pool came to a hold, during the awaits above:
                # nothing is sent, and a process started for this input is released, as a halt would.
                if attached:
                    await live.close(STOP_CLOSE)
                return
            try:
                await live.send(_input(wakes, untold, image_types=_image_types(live), notes=notes),
                                [w[0] for w in wakes], told_lost=untold)
            except c.RuntimeFailure as exc:
                await self._send_failed(live, exc, [w[0] for w in wakes], steering=steering)
                return
            except records.StaleEpoch as exc:
                log.warning("storm: session %s moved to a new epoch while sending (%s); closing the stale process",
                            session_id, exc)
                live.stale = True
                self.fenced(live)
                return
            if steering is None:
                self._notes_delivered(live.meta)
        now = self.clock.time()
        for _wid, _text, _meta, created, _reason in wakes:
            if (stamp := parse_ts(created)) is not None:
                self._wake_to_start.append(max(0.0, now - stamp.timestamp()) * 1000)

    async def _attach(self, session_id: str) -> LiveSession | None:
        """Start a process for a cold session in its agent's current account's
        pool: a new epoch (everything an older process might still say is
        fenced off), the preparers (a thread's worktree), then the runtime
        opens it, resuming the CLI's own session. A retryable failure backs
        off; one that is not waits for the person's next message, and so does
        a stored spec that no longer passes ``check()`` and the preset's
        ``requires`` (ch 01 §6): it is never opened."""
        meta = await self.meta(session_id)
        row = await self.store.read(lambda conn: sessions_db.attach_facts(conn, session_id))
        spec_json, requires_json, native_id, epoch = row
        spec = spec_from_json(spec_json)
        runtime = self._runtimes(meta.agent)
        account = await self._read_account(meta.agent)
        pool = pool_id(meta.agent, account)
        # The comms token is bound to the epoch this attach starts (ch 07 §9.2).
        token = secrets.token_urlsafe(TOKEN_BYTES) if wants_session_token(spec) else None

        def bump(w: Writes) -> int | None:
            if sessions_db.session_retired_at(w, session_id) is not None:
                return None             # retired meanwhile: its successor has its wakes
            records.fence(w, session_id, epoch)
            new = sessions_db.next_epoch(w, session_id)
            if token is not None:
                # The previous epoch's token stays known (its process gets 409 epoch_stale); older ones go.
                sessions_db.delete_comms_tokens_before(w, session_id, new - 1)
                sessions_db.insert_comms_token(w, sha256=token_digest(token), session_id=session_id, epoch=new,
                                               now=w.now)
            records.set_status(w, meta.ids, "starting", new)
            return new
        epoch = await self.write(bump)
        if epoch is None:
            return None
        live = LiveSession(self, meta, runtime, spec, epoch, native_id, pool, account=account,
                           session_token=token) if runtime else None
        try:
            if live is None:
                raise c.RuntimeFailure("unsupported", f"{meta.agent} has no storm runtime in this server")
            _admit(runtime, live.spec, json.loads(requires_json), meta.agent)     # SpecRefused: not retryable
            for preparer in self._preparers:
                await preparer.prepare(self, meta, live.spec)
            await self._before_turn(meta, live.spec)
            self._live[session_id] = live
            async with live.lock:           # an update or Stop meanwhile waits for the process
                await live.attach()
        except asyncio.CancelledError:
            self._live.pop(session_id, None)        # the runtime discards what it started
            self.advisory.forget_session(session_id)
            raise
        except Exception as exc:  # noqa: BLE001 - any failure to open leaves the session cold, retried or held
            self._live.pop(session_id, None)
            self.advisory.forget_session(session_id)    # its process (if one started) isn't the session's now
            message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            needs = _runtime_needs(exc)
            lacks = needs is not None and await self._runtime_lacks(meta.agent, needs)
            # A runtime that reads as usable again had a passing gap (its CLI replaced mid-update): start again.
            retryable = needs is not None or (getattr(exc, "retryable", True) if isinstance(exc, c.RuntimeFailure)
                                              else True)
            log.warning("storm: session %s could not open (%s): %s", session_id,
                        "waiting for its runtime" if lacks else "retrying" if retryable
                        else "waiting for the next message", message)

            def failed(w: Writes) -> None:
                records.fence(w, session_id, epoch)
                records.set_status(w, meta.ids, "cold", epoch, {"reason": "open_failed", "error": message,
                                                                "retryable": retryable})
            with contextlib.suppress(Exception):
                await self.write(failed)
            if lacks:
                waits = "its CLI to be installed" if needs == "installed" else "its sign-in"
                self._unavailable[meta.agent] = (needs, f"{meta.agent} waits for {waits} ({message})")
                self._runtime_read(meta.agent, self.advisory.snapshot().runtimes.get(meta.agent))
                self.kick()
            elif retryable:
                await self._start_failed(session_id, message)
            else:
                self._hold_for_person(session_id, message)
            return None
        return live

    async def _before_turn(self, meta: Meta, spec: c.SessionSpec) -> None:
        """The checks before a turn starts. They only report (ch 16 §11.2),
        so one that fails is logged and the turn starts anyway."""
        for check in self._checks:
            try:
                await check.before_turn(self, meta, spec)
            except Exception:  # noqa: BLE001 - a report that failed never holds a turn back
                log.exception("storm: a check before %s's turn failed; the turn starts", meta.id)

    async def _turn_notes(self, meta: Meta, spec: c.SessionSpec) -> tuple[str, ...]:
        """What a new turn's input starts with (``ports.TurnNote``): each
        note bounded by ``NOTE_WAIT_S``; one that fails or is late is
        logged and left out."""
        if not self._notes:
            return ()
        since = await self.store.read(lambda conn: turns_db.last_turn_start(conn, meta.id))
        if not since:
            return ()
        out = []
        for provider in self._notes:
            try:
                text = await asyncio.wait_for(provider.note(self, meta, spec, since), NOTE_WAIT_S)
            except Exception:  # noqa: BLE001 - a note is never a reason not to start (TimeoutError included)
                log.warning("storm: a note for %s's turn failed or was late; the turn starts without it",
                            meta.id, exc_info=True)
                continue
            if text:
                out.append(text)
        return tuple(out)

    def _notes_delivered(self, meta: Meta) -> None:
        for provider in self._notes:
            try:
                provider.delivered(meta)
            except Exception:  # noqa: BLE001 - a note's bookkeeping never fails a sent turn
                log.warning("storm: a note provider failed to record %s's delivery", meta.id, exc_info=True)

    async def _send_failed(self, live: LiveSession, exc: c.RuntimeFailure, wake_ids: list[str], *,
                           steering: str | None = None) -> None:
        """``send`` refused: the wakes were never handed to a turn, so they
        stay queued, unless they can never be sent (dropped, with the
        reason). A limit closes the pool; a message the CLI didn't take into
        its running turn (``steering``: that turn) waits for the turn's end,
        which admits it as a new turn, and nothing is steered into that turn
        again; a changed login (``credentials_changed``) recycles the process
        and waits for a fresh one; any other failure that may pass backs the
        session off (ch 07 §5.1), and one that won't waits for the person's
        next message, saying why: never an immediate retry."""
        log.warning("storm: sending to session %s failed: %s", live.meta.id, exc.message)
        if exc.code == "rate_limited":
            # The runtime's own word on a limit, reported as any other (a window it doesn't name).
            self.advisory.record_usage(live.meta.agent, live.account, c.RateLimit(
                session=live.meta.id, ts=iso(self.clock.time()), seq=0, status="limited",
                resets_at=iso(exc.retry_at.timestamp()) if exc.retry_at else None))
            await self._refresh_pool(live.pool)
        elif exc.code in ("unsupported", "spec_refused"):
            def drop(w: Writes) -> None:
                sessions_db.drop_queued_wakes(w.tx.conn, wake_ids, w.now)
                scrub(w.tx, wake_ids)
                w.append("session", {"status": live.status(), "reason": "input_refused", "error": exc.message,
                                     "wakes_dropped": wake_ids}, **live.meta.ids.columns(epoch=live.epoch))
            await live.write(drop)
        elif exc.code == "process_died":
            live.dying = True           # not again: the pump records the end, then it starts afresh
        elif exc.code == "credentials_changed":
            # Its login changed since its process started: recycled now (its notice may have marked it while
            # the send was under way, the session busy), and a fresh process takes the input. Nothing backs off.
            if steering is not None:
                live.unsteered_turn = steering
            await self.credentials_changed(live)
            self.became_idle(live)
        elif steering is not None:
            live.unsteered_turn = steering
        elif exc.retryable:
            self._retry_later(live.meta.id, exc.message)
        else:
            self._hold_for_person(live.meta.id, exc.message)
            await live.write(lambda w: w.append("session", {"status": live.status(), "reason": "send_failed",
                                                            "error": exc.message},
                                                **live.meta.ids.columns(epoch=live.epoch)))

    async def _interrupt_for_now(self, live: LiveSession) -> None:
        """"Send now": interrupt the running turn; its end admits the wakes.
        The check at delivery can pass with no turn running yet, so the
        background runs the interrupt would stop are checked again here, as it
        acts (§0.68): if no queued ``now`` confirmed that count, nothing is
        stopped and those wakes are added to the turn instead (ch 07 §4.2)."""
        async with live.lock:
            turn = live.facts.turn
            if turn is None or live.interrupted_turn == turn.id or self.held(live.meta) is not None:
                return                          # the founder's halt ends a held turn; "now" starts nothing
            urgent = await self.store.read(lambda conn: sessions_db.queued_now_wakes(conn, live.meta.id))
            if not urgent or live.facts.turn is not turn:
                return                          # taken, or the turn ended meanwhile: its end admits the wakes
            count = _runs_an_interrupt_stops(live)
            if count and all(confirmed != count for _id, confirmed in urgent):
                log.info("storm: a send-now for session %s would stop %d unconfirmed background run(s); "
                         "added to the turn instead", live.meta.id, count)
                def demote(w: Writes) -> None:
                    added = [r[0] for wake_id, _confirmed in urgent for r in sessions_db.make_wake_add(w, wake_id)]
                    if added:           # said, so the person sees it joined the turn and nothing was stopped
                        w.append("session", {"status": live.status(), "reason": NOW_BECAME_ADD, "wakes": added,
                                             "runs": count}, **live.meta.ids.columns(epoch=live.epoch))
                await self.write(demote)
                return
            live.interrupted_turn = turn.id      # once per turn: the engine's view of it may lag
            await live.stop(by=None)

    def _ready(self, session_id: str) -> bool:
        backoff = self._backoff.get(session_id)
        return backoff is None or backoff.not_before <= self.clock.monotonic()

    def _retry_later(self, session_id: str, why: str, *, failed_starts: int | None = None) -> None:
        last = self._backoff.get(session_id)
        delay = min(RETRY_MAX_S, last.delay * 2 if last and last.delay else RETRY_FIRST_S)
        jittered = delay * random.uniform(1 - RETRY_JITTER, 1 + RETRY_JITTER)
        starts = failed_starts if failed_starts is not None else (last.failed_starts if last else 0)
        backoff = self._backoff[session_id] = _Backoff(self.clock.monotonic() + jittered, delay, why, starts)

        def over() -> None:                 # the timer ends the wait: uvloop's can fire about a millisecond early
            backoff.not_before = self.clock.monotonic()
            self.kick()
        self._timer(f"retry:{session_id}", jittered, over)

    async def _start_failed(self, session_id: str, why: str) -> None:
        """A start failed (retryably)."""
        held = self._count_failed_start(session_id, why)
        if held is not None:
            await self._say_start_failed(session_id, held)

    def _count_failed_start(self, session_id: str, why: str) -> str | None:
        """Count a failed start and back the session off. After
        ``MAX_FAILED_STARTS`` in a row it waits for the person instead: the
        answer is what to tell them, else None. It tries again on their next
        message."""
        last = self._backoff.get(session_id)
        count = (last.failed_starts if last else 0) + 1
        if count < MAX_FAILED_STARTS:
            self._retry_later(session_id, why, failed_starts=count)
            return None
        message = f"its CLI failed {count} times in a row ({why}). Fix that, then send a message to try again."
        self._hold_for_person(session_id, message, failed_starts=count)
        return message

    async def _say_start_failed(self, session_id: str, message: str) -> None:
        meta = await self.meta(session_id)

        def say(w: Writes) -> None:
            status, epoch = sessions_db.status_and_epoch(w, session_id)
            w.append("session", {"status": status, "reason": "start_failed", "error": message, "retryable": False},
                     **meta.ids.columns(epoch=epoch))
        await self.write(say)

    def _hold_for_person(self, session_id: str, why: str, *, failed_starts: int = 0) -> None:
        """No retry until the person sends again (or changes the session)."""
        self._backoff[session_id] = _Backoff(math.inf, 0.0, why, failed_starts)
        self._cancel_timer(f"retry:{session_id}")

    def _clear_hold(self, session_id: str) -> None:
        backoff = self._backoff.get(session_id)
        if backoff is not None and backoff.not_before == math.inf:
            del self._backoff[session_id]

    async def _wait(self, session_id: str, wait: Wait) -> None:
        """A cold session with a ready wake that a gate holds back waits as
        ``queued``, saying why (ch 07 §2): its ``session`` event carries the
        wait (``waiting``) and, for older readers, its sentence (``reason``).
        Only a session still unretired, not starting or running, with a
        queued wake goes ``queued``: one retired, started or emptied during
        the admission pass's awaits is left as it is (a retired one would
        otherwise stay ``queued`` for good: nothing admits it again)."""
        if self._queued.get(session_id) == wait:
            return
        meta = await self.meta(session_id)

        def queue(w: Writes) -> bool:
            row = sessions_db.status_and_retired_at(w, session_id)
            if (row is None or row[1] is not None or row[0] in BUSY_STATES
                    or not sessions_db.has_queued_wake(w, session_id)):
                return False
            records.set_status(w, meta.ids, "queued", _epoch_of(w, session_id),
                               {"reason": wait.reason, "waiting": wait.as_dict()})
            return True
        if await self.write(queue):
            self._queued[session_id] = wait
