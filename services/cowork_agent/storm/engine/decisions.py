"""The person's decisions: calls held for them, items parked when their process is gone, and the answer's way back.

Part of ``Engine`` (``engine.engine``), which holds the state and starts everything.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Callable, Iterable, Mapping, Sequence

from app.db.repositories import sessions as sessions_db
from services.cowork_agent.storm.engine.common import ID_HEX
from services.cowork_agent.storm.engine.model import PERSON_MESSAGE, AlreadyDecided, CallRef, Decision, Delivery, Wake
from services.cowork_agent.storm.engine.ports import Writes, iso
from services.cowork_agent.storm.engine.session import GRANT_TTL_S, LiveSession

log = logging.getLogger(__name__)


def _decision_text(call: CallRef, decision: Decision) -> str:
    if call.kind == "question":
        answers = "; ".join(f"{q}: {a}" for q, a in (decision.answers or {}).items())
        return f"The person answered your question ({call.summary}): {answers or 'no answer'}."
    if decision.allow:
        return f"The person allowed {call.summary}. Run it again."
    note = f" Their note: {decision.message}" if decision.message else ""
    return f"The person denied {call.summary}.{note}"


class Decisions:
    """Review items as the engine sees them: held, parked, decided, withdrawn."""

    async def held_items(self, session_id: str) -> list[str]:
        """The open review items the session's process holds a call for."""
        await self.meta(session_id)
        live = self._live.get(session_id)
        return live.held_items() if live is not None else []

    async def deliver_decision(self, item_id: str, decision: Decision, call: CallRef,
                               record: Callable[[Writes, Delivery], int]) -> Delivery:
        """The person decided the item asked for ``call``. ``record`` writes
        the decision (and its ``review.decided``) in the engine's transaction,
        compare-and-set on the item still being open (else it raises
        ``AlreadyDecided``), and returns that event's seq. The decision
        commits first; only then is anything delivered:

        * the call is still held by the process that asked: the answer goes
          into it (``in_call``);
        * otherwise (parked, its process gone, a later epoch running the
          session): an allowed permission becomes a single-use grant plus a
          ``now`` wake, anything else a ``now`` wake carrying the answer
          (ch 07 §6, §9.2).

        A failed write delivers nothing and leaves a held call held; a second
        decision while one is being written is refused (``AlreadyDecided``)."""
        if item_id in self._deciding:
            raise AlreadyDecided(item_id)
        self._deciding.add(item_id)
        try:
            return await self._deliver_decision(item_id, decision, call, record)
        finally:
            self._deciding.discard(item_id)

    async def _deliver_decision(self, item_id: str, decision: Decision, call: CallRef,
                                record: Callable[[Writes, Delivery], int]) -> Delivery:
        live = self._live.get(call.session_id)
        held = live.held_by_item(item_id) if live is not None and live.epoch == call.epoch and not live.stale \
            else None
        if held is not None and not held.future.done():
            await live.answer(held, decision, record)
            return "in_call"
        grant = call.kind == "permission" and decision.allow
        delivery: Delivery = "grant" if grant else "wake"
        expires = iso(self.clock.time() + GRANT_TTL_S)

        def deliver(w: Writes) -> None:
            seq = record(w, delivery)
            if grant:
                sessions_db.insert_grant(w, grant_id=f"grant_{uuid.uuid4().hex[:ID_HEX]}",
                                         session_id=call.session_id, tool=call.tool,
                                         input_sha256=call.input_sha256, now=w.now, expires_at=expires)
            # As typed for the asking session; plain text, so the scrub that
            # consumes it redacts it as it stands (§0.112).
            w.wake(call.session_id, Wake(id=f"review:{item_id}:{seq}", text=_decision_text(call, decision),
                                         priority="now", reason="review", origin="system"))
        if held is not None:            # its call died with the process: settled here, never parked again
            await live.settle(held, deliver)
        else:
            await self.write(deliver)
        return delivery

    def _read_holds(self) -> Callable[[Any], dict[str, tuple[list[str], str | None]]]:
        """A store read: each session's open items its process no longer
        holds a call for (parked, or whose park failed), with the earliest
        expiry. Unparked items that were decided, withdrawn or expired are
        let go."""
        now = iso(self.clock.time())
        unparked = {s: set(items) for s, items in self._unparked.items()}

        def read(conn) -> dict[str, tuple[list[str], str | None]]:
            holds = {s: (items.split(), expires) for s, items, expires in sessions_db.decision_holds(conn, now)}
            for session_id, items in unparked.items():
                for item, expires in sessions_db.open_items_among(conn, items, now):
                    have, soonest = holds.get(session_id, ([], None))
                    holds[session_id] = (sorted({*have, item}), min(filter(None, (soonest, expires)), default=None))
            return holds
        return read

    def _forget_unparked(self, holds: Mapping[str, tuple[list[str], str | None]]) -> None:
        for session_id in list(self._unparked):
            self._unparked[session_id] &= set(holds.get(session_id, ([], None))[0])
            if not self._unparked[session_id]:
                del self._unparked[session_id]

    async def _holds(self, session_ids: Iterable[str]) -> dict[str, list[str]]:
        """The items each of these sessions waits on a decision for."""
        ids = set(session_ids)
        holds = await self.store.read(self._read_holds())
        return {s: items for s, (items, _expires) in holds.items() if s in ids}

    def park_item(self, w: Writes, session_id: str, item_id: str, reason: str) -> None:
        """Park an item whose call is gone (inside a transaction). If the
        review queue fails, only its part is undone and the session is held
        as if the item were parked (fail closed): no open item whose call is
        gone is ever left without a hold."""
        w.execute("SAVEPOINT park")
        try:
            self.desk.park(w, item_id, reason)
        except Exception as exc:  # noqa: BLE001 - the hold below stands in for the park
            w.execute("ROLLBACK TO park")
            log.error("storm: the review queue could not park %s (%s); holding session %s until it is decided",
                      item_id, getattr(exc, "message", exc), session_id)
            self._unparked.setdefault(session_id, set()).add(item_id)
        finally:
            w.execute("RELEASE park")

    def _person_replied(self, w: Writes, session_id: str, delivery: str | None) -> None:
        """Withdraw what the person's delivered message answers; a review-queue failure undoes only its own part."""
        w.execute("SAVEPOINT replied")
        try:
            self.desk.person_replied(w, session_id, delivery=delivery)
        except Exception as exc:  # noqa: BLE001 - the message goes through without it
            w.execute("ROLLBACK TO replied")
            log.error("storm: the review queue could not close what session %s's new message answers (%s)",
                      session_id, getattr(exc, "message", exc))
        finally:
            w.execute("RELEASE replied")

    async def _person_moved_on(self, live: LiveSession) -> bool:
        """The person wrote to a session that waits on a decision: they have
        moved on, so its items whose call is gone are withdrawn as
        superseded, before their message reaches the agent (one action, one
        item: if the agent still needs it, it asks again). False if that
        failed: nothing is sent, the wakes wait (fail closed)."""
        session_id = live.meta.id
        unparked = sorted(self._unparked.get(session_id, ()))

        def withdraw(w: Writes) -> None:
            if sessions_db.has_open_parked_item(w, session_id):
                self.desk.supersede(w, session_id, by=PERSON_MESSAGE)
            for item in unparked:
                if sessions_db.is_item_open(w, item):
                    self.desk.withdraw(w, item, "superseded")
        try:
            await live.write(withdraw)
        except Exception as exc:  # noqa: BLE001 - a decision could still replay the action: don't run
            log.error("storm: could not withdraw the items session %s waits on (%s); its message waits",
                      session_id, getattr(exc, "message", exc))
            return False
        if self._unparked.get(session_id) is not None:
            self._unparked[session_id] -= set(unparked)
            if not self._unparked[session_id]:
                del self._unparked[session_id]
        return True

    async def _park_restarted(self, items: Sequence[str]) -> None:
        """The calls a restart left held are parked through the review queue
        (the decision then comes back as a grant and a wake)."""
        if not items:
            return

        def park(w: Writes) -> None:
            for item in items:
                row = sessions_db.item_session(w, item)
                self.park_item(w, row[0] if row else "", item, "restart")
        await self.write(park)

    def _release_withdrawn(self, withdrawn: Mapping[str, Any]) -> None:
        """Deny a call still held for a just-withdrawn item, since its decision can no longer come."""
        item = withdrawn.get("id")
        for live in self._live.values():
            held = live.held_by_item(item) if item else None
            if held is not None and not held.future.done():
                self._spawn(live.release(held, withdrawn), f"storm-withdrawn:{item}")
                return
