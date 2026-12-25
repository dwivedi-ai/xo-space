"""Calls held for the person: opened as a review item, answered, withdrawn, or parked with the process.

Part of ``LiveSession`` (``engine.session``), which holds the state and writes.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Callable, Mapping

from app.db.repositories import sessions as sessions_db
from services.cowork_agent.storm.engine.model import PERSON_MESSAGE, AlreadyDecided, Ask, CallRef, Decision
from services.cowork_agent.storm.engine.places import policy_view
from services.cowork_agent.storm.engine.ports import Writes, iso
from services.cowork_agent.storm.engine.records import StaleEpoch
from services.cowork_agent.storm.engine.session_state import Held
from services.cowork_agent.storm.review import Grant, PolicyContext, SessionRef, rule_store
from services.cowork_agent.storm.runs import records as run_records
from services.cowork_agent.storm.store import StoreFailed

HOST_ERROR = "XO could not check this action (host error), so it was not allowed."
#: What a call still held hears when its item is withdrawn undecided.
REPLIED_INSTEAD = ("Nothing was decided here: the owner answered in the thread instead, and their message follows. "
                   "Ask again only if it doesn't settle this.")
WITHDRAWN_UNDECIDED = "Nothing was decided: XO withdrew this request ({reason}). Ask again if you still need it."
#: How often a withdrawn call's release looks again while a decision's write is in flight.
RELEASE_POLL_S = 0.05


class HeldCalls:
    """The calls of a live session that wait for the person, from question to answer."""

    async def park_held(self) -> None:
        """Shutdown: park every call this process still holds before it is
        closed, so the decision comes back as a grant and a wake however
        long the close takes. The call is not answered (the CLI would carry
        on) and the session's state doesn't change here; its end records
        that, without parking these again."""
        items = [h.item_id for h in self.facts.held.values() if h.item_id and not h.future.done()
                 and h.item_id not in self._parked_ahead]
        if not items or self.ended or self.stale:
            return

        def park(w: Writes) -> None:
            for item in items:
                self.engine.park_item(w, self.meta.id, item, "process_ended")
        with contextlib.suppress(StaleEpoch, StoreFailed):
            await self.write(park)
            self._parked_ahead.update(items)

    async def answer(self, held: Held, decision: Decision, record: Callable[[Writes, str], int]) -> None:
        """The person decided a call still held in this process: the decision
        commits first, then the answer goes into the call (``in_call``). If
        the write fails the call stays held; a second decision meanwhile is
        refused."""
        if held.deciding:
            raise AlreadyDecided(held.item_id or held.request_id)
        held.deciding = True
        try:
            await self.settle(held, lambda w: record(w, "in_call"))
        finally:
            held.deciding = False
        if not held.future.done():
            held.future.set_result(decision)

    async def settle(self, held: Held, fn: Callable[[Writes], Any]) -> Any:
        """Write ``fn`` and, with it, take ``held`` off the session; put it
        back if the write fails. A sub-agent with no other call held works
        again (``run.state running``) in the same write."""
        resumed = False

        def take() -> Callable[[], None]:
            nonlocal resumed
            self.facts.held.pop(held.request_id, None)
            resumed = held.run is not None and held.run not in self._waiting_runs()
            return lambda: self.facts.held.__setitem__(held.request_id, held)

        def change(w: Writes) -> Any:
            out = fn(w)
            if resumed:
                run_records.set_waiting(w, self.meta.ids, held.run, waiting=False, turn_id=None, epoch=self.epoch)
            return out
        out = await self.write(change, prepare=take)
        if self.facts.turn is not None:
            self.facts.turn.waiting_ms += int((self.engine.clock.monotonic() - held.since) * 1000)
        if resumed:
            self.engine.runs_changed(self)
        self._after_change()
        return out

    async def release(self, held: Held, withdrawn: Mapping[str, Any]) -> None:
        """Deny a held call whose item was withdrawn, with a note why; waits out a decision being written meanwhile."""
        while held.deciding:
            await asyncio.sleep(RELEASE_POLL_S)
        if held.future.done() or self.facts.held.get(held.request_id) is not held:
            return
        note = REPLIED_INSTEAD if withdrawn.get("by") == PERSON_MESSAGE else \
            WITHDRAWN_UNDECIDED.format(reason=withdrawn.get("reason") or "withdrawn")
        await self.settle(held, lambda w: None)
        if not held.future.done():
            held.future.set_result(Decision(allow=False, message=note,
                                            answers={q: note for q in held.questions} if held.questions else None))

    def held_by_item(self, item_id: str) -> Held | None:
        return next((h for h in self.facts.held.values() if h.item_id == item_id), None)

    async def hold(self, kind: str, request_id: str, ask: Ask, call: CallRef) -> Any:
        """Open a review item and wait for the person, as long as it takes
        (ch 07 §6). Returns the ``Decision``. Raises
        ``ReviewUnavailable`` (and the like) when no item could open."""
        held = Held(request_id=request_id, kind=kind, call=call, since=self.engine.clock.monotonic(),
                    future=asyncio.get_running_loop().create_future(), run=ask.run,
                    questions=tuple(str(q.get("id")) for q in ask.question.questions) if ask.question else ())
        self.engine.became_busy(self)

        def prepare() -> Callable[[], None]:
            self.facts.held[request_id] = held
            return lambda: self.facts.held.pop(request_id, None)

        def open_item(w: Writes) -> None:
            # Set before the commit is announced: a decision can come back
            # the moment the item is seen.
            held.item_id = self.engine.desk.open(w, ask)
            # One action, one item: a parked item for this same call (its
            # process ended before the person decided) is withdrawn.
            self.engine.desk.supersede(w, self.meta.id, by=held.item_id, call=call)
            if ask.run is not None:          # its sub-agent waits on the person (ch 14 §2.1)
                run_records.set_waiting(w, self.meta.ids, ask.run, waiting=True, turn_id=ask.turn_id,
                                        epoch=self.epoch)
        opening = asyncio.ensure_future(self.write(open_item, prepare=prepare))
        try:
            await asyncio.shield(opening)
        except asyncio.CancelledError:
            # The CLI withdrew the call (or ended) while the item opened: the
            # item still opens, and the pump settles it as for a held call.
            with contextlib.suppress(Exception):
                await opening
            raise
        except BaseException:
            held.item_id = None
            self._after_change()
            raise
        if ask.run is not None:
            self.engine.runs_changed(self)
        return await held.future

    async def policy_context(self) -> tuple[PolicyContext, SessionRef]:
        if self._policy is None:
            self._policy = await asyncio.to_thread(
                policy_view, session_id=self.meta.id, role=self.meta.role, preset=self.meta.preset,
                cwd=self.spec.cwd, thread_ts=self.meta.thread_ts, project_pid=self.meta.project_pid,
                project_config_paths=self.engine.project_config_paths)
        places, ref = self._policy
        now = iso(self.engine.clock.time())
        session_id, project_pid, thread_ts = self.meta.id, self.meta.project_pid, self.meta.thread_ts

        def read(conn) -> tuple[list, tuple, frozenset[str]]:
            grants = sessions_db.usable_grants(conn, session_id, now)
            return (grants, *rule_store.for_policy(conn, project_pid, thread_ts))
        grants, rules, revoked = await self.engine.store.read(read)
        ctx = PolicyContext(places=places, now=now, rules=rules, revoked_defaults=revoked,
                            grants=tuple(Grant(*g) for g in grants), xo_ports=self.engine.xo_ports)
        return ctx, ref
