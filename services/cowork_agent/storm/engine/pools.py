"""The pools: each agent account's state, and what a change of it does (ch 07 §5).

Recomputed from the space advisory's facts; the paid gate halts the sessions
of a pool it holds. Part of ``Engine`` (``engine.engine``), which holds the state and starts everything.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterable

from app.db.repositories import sessions as sessions_db
from services import advisory as space_advisory
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.control.halt import Halted
from services.cowork_agent.storm.engine import admission
from services.cowork_agent.storm.engine.admission import Pool
from services.cowork_agent.storm.engine.common import _try
from services.cowork_agent.storm.engine.model import Ask, Wake
from services.cowork_agent.storm.engine.ports import Writes
from services.cowork_agent.storm.records import intents
from services.cowork_agent.storm.store import RESUME_NOTE, last_step
from services.timestamps import parse_ts

log = logging.getLogger(__name__)

#: A pool's account when the runtime reports none (logged out, or no way to tell).
DEFAULT_ACCOUNT = "default"
#: How long a failed start waits for the advisory's read of its runtime.
RUNTIME_READ_S = 10.0
#: The least time between two reads of an unavailable runtime that waiting work asks for.
RUNTIME_RECHECK_S = 5.0
#: Who halts a pool's sessions at the paid gate, and the halt's reason.
ENGINE = "engine"
PAID_HALT = "paid_threshold"
#: Why such a halt ended a turn, in its session's note.
PAID_HALTED = "because its account reached the founder's paid-usage hold"


def pool_id(agent: str, account: str | None) -> str:
    """A pool is one agent's account (ch 07 §5.1)."""
    return f"{agent}:{account or DEFAULT_ACCOUNT}"


def pool_agent(pool: str) -> str:
    """The agent a pool id belongs to (``pool_id``'s first part)."""
    return pool.split(":", 1)[0]


def pool_account(pool: str) -> str | None:
    """The account a pool id names (``pool_id``'s second part), as the
    runtime reported it: None for one that reported none."""
    account = pool.split(":", 1)[1] if ":" in pool else DEFAULT_ACCOUNT
    return None if account == DEFAULT_ACCOUNT else account


def _paid_ask(pool: Pool, credits: float | None = None) -> Ask:
    """The founder's question on a pool the paid gate holds under ``ask``:
    one per window (its subject), or per allowance for an account with no
    window. Its words say what the hold is about (``Pool.cause``)."""
    agent = pool_agent(pool.id)
    used = max((w.utilization or 0.0 for w in pool.windows.values()), default=0.0)
    until = f"until {pool.resets_at}" if pool.resets_at else "for now"
    if pool.cause == admission.PAID_UNKNOWN:
        said = (f"XO can't tell whether your {agent} account would go on to paid usage"
                + (f" (it has used {used:.0%} of a usage window)" if used else "") + ".")
    elif pool.cause == admission.PAID_IN_USE and not pool.windows:
        said = f"Your {agent} account bills every token (an API key, with no usage window)."
    elif pool.cause == admission.PAID_IN_USE:
        said = f"Your {agent} account is on paid usage."
    else:
        said = f"Your {agent} account has used {used:.0%} of a usage window and can go on to paid usage."
    return Ask(kind="usage", pool=pool.id, subject=pool.subject, resets_at=pool.resets_at,
               title=f"{said} Continue, paying as it goes, {until}, or wait?",
               facts={"agent": agent, "cause": pool.cause, "used": round(used, 4) if pool.windows else None,
                      "credits": credits, "login": "subscription" if pool.windows else "api_key"})


class Pools:
    """The accounts' pools as the engine keeps them."""

    def pool(self, agent: str, account: str | None) -> Pool:
        """The pool of ``agent``'s ``account`` as it stands now."""
        return self._compute(pool_id(agent, account))

    def _credits(self, pid: str) -> float | None:
        """The account's credit balance as the advisory knows it now, for the
        person's paid question (None: not reported, or stale)."""
        facts = self.advisory.live_usage.account(pool_agent(pid), pool_account(pid))
        return facts.paid.credits.at(self.advisory.now()).value if facts is not None else None

    def paid_pools(self) -> list[dict[str, Any]]:
        """Each pool this engine knows, as the founder's paid setting leaves
        it now: its effective mode and where that comes from (the pool's own,
        the Space's, or the default), its state, why and until when."""
        now_s = self.advisory.now()
        out = []
        for pid in sorted({*self._pools, *(live.pool for live in self._live.values())}):
            pool = self._compute(pid)
            own = self._intents.get(("pool", pid, "paid"))
            space = self._intents.get((*intents.SPACE, "paid"))
            if own is not None and own.live(now_s):
                mode, source = own.value, "pool"
            elif space is not None and space.live(now_s):
                mode, source = space.value, "space"
            else:
                mode, source = intents.PAID_DEFAULT, "default"
            out.append({"pool": pid, "agent": pool_agent(pid), "mode": mode, "source": source, "state": pool.state,
                        "reason": pool.reason, "resets_at": pool.resets_at, "asking": pool.question})
        return out

    async def _current_pool(self, agent: str) -> str:
        """The pool a process of ``agent`` started now runs in: its account is
        read each time (``describe()`` keeps its probes, so this is cheap), so a
        reconnect while nothing runs moves new work to the new account."""
        return pool_id(agent, await self._read_account(agent))

    async def _read_account(self, agent: str) -> str | None:
        runtime = self._runtimes(agent)
        try:
            info = await runtime.describe() if runtime is not None else None
        except c.RuntimeFailure as exc:
            log.info("storm: %s's account is unknown (%s)", agent, exc.message)
            return None
        return info.account if info is not None and info.logged_in else None

    async def refresh_pools(self, pool_ids: Iterable[str] | None = None) -> list[Halted]:
        """Recompute these pools (by default every pool this engine knows),
        and halt the live sessions of each one the paid gate holds on known
        facts (the threshold watcher, plan W3): they then wait in admission
        until the reset or the founder's answer. Returns the halts."""
        ids = pool_ids if pool_ids is not None else [*self._pools, *(live.pool for live in self._live.values())]
        halted: list[Halted] = []
        for pid in dict.fromkeys(ids):
            if (await self._refresh_pool(pid)).halts:
                halted += await self._halt_pool(pid)
        return halted

    def _usage_changed(self, snapshot: space_advisory.Snapshot,
                       changed: frozenset[space_advisory.AccountId]) -> None:
        """The advisory's listener: the pools of the accounts whose usage
        facts changed are recomputed, and only those (its version also rises
        with each sample of the machine)."""
        if self._closing:
            return
        for agent in list(self._unavailable):
            self._runtime_read(agent, snapshot.runtimes.get(agent))
        if changed:
            self._spawn(self.refresh_pools(sorted(pool_id(agent, account) for agent, account in changed)),
                        "storm-pools")

    async def _runtime_lacks(self, agent: str, needs: str) -> bool:
        """Whether a fresh read of ``agent``'s runtime confirms it lacks ``needs``; False when it can't be read."""
        facts = await self.advisory.read_runtime(agent, RUNTIME_READ_S)
        return facts is not None and not getattr(facts, needs)

    def _recheck_runtime(self, agent: str) -> None:
        """Only a runtime outside the advisory's loop needs a retry while work waits."""
        if agent in self._checking or self.advisory.polls_runtime(agent):
            return
        self._checking.add(agent)

        async def read() -> None:
            try:
                await self.advisory.read_runtime(agent, RUNTIME_READ_S)
            finally:
                self._checking.discard(agent)
                if agent in self._unavailable:
                    self.kick()
        self.run_later(f"runtime:{agent}", RUNTIME_RECHECK_S, read)

    def _runtime_read(self, agent: str, facts: Any) -> None:
        """Facts read of ``agent``'s runtime: once it has what it lacked, its waiting sessions start."""
        lack = self._unavailable.get(agent)
        if lack is None or facts is None or not getattr(facts, lack[0]):
            return
        del self._unavailable[agent]
        self._checking.discard(agent)
        self._cancel_timer(f"runtime:{agent}")
        log.info("storm: %s's runtime is usable again; its waiting sessions start", agent)
        self.kick()

    def _compute(self, pid: str) -> Pool:
        """The pool as it stands now (``admission.standing``): the advisory's
        facts for its account, as of now, the founder's paid intent and
        answers, and what the engine saw (an overload). Each window's value
        is kept as the lower bound that stands once the advisory's fact
        ages out, until that window's reset."""
        agent, account = pool_agent(pid), pool_account(pid)
        now_s = self.advisory.now()
        facts = self.advisory.live_usage.account(agent, account)
        windows = admission.windows_now(facts, self._last.get(pid, {}), now_s)
        self._last[pid] = {name: w for name, w in windows.items() if w.ends is not None}
        mode = intents.paid_mode(pid, self._intents, now_s)
        return admission.standing(pid, windows, facts.paid if facts is not None else space_advisory.Paid(),
                                  mode=mode.value if mode is not None else intents.PAID_DEFAULT,
                                  answers=self._answers,
                                  overloaded=pid in self._overloaded, now_s=now_s)

    async def _refresh_pool(self, pid: str) -> Pool:
        """Recompute the pool and act on what changed: its row and ``pool``
        event (its state, reset or reason), the founder's question for this
        window under ``ask`` (asked once: its subject), and a look again when
        its hold may end by itself."""
        async with self._pool_lock(pid):
            pool = self._compute(pid)
            before = self._pools.get(pid, Pool(pid))
            changed = (pool.state, pool.resets_at, pool.reason) != (before.state, before.resets_at, before.reason)
            # Asked as the pool comes to it: a review queue that can't take the question leaves it held, unasked.
            ask = _paid_ask(pool, self._credits(pid)) if pool.subject is not None and changed else None
            # A question this pool no longer stands on (the founder changed the mode, its window reset) is settled.
            settled = [subject for subject, said in self._answers.items() if said == "open"
                       and subject.startswith(f"{admission.PAID_SUBJECT}{pid}:") and subject != pool.question]
            if changed:
                asked: list[str] = []

                def save(w: Writes) -> None:
                    sessions_db.save_pool(w, pid, pool.state, pool.resets_at, w.now)
                    w.append("pool", {"pool": pid, "state": pool.state, "resets_at": pool.resets_at,
                                      "reason": pool.reason, "was": before.state})
                    if ask is not None:
                        _try(w, "usage", lambda: asked.append(self.desk.open(w, ask)))
                    for subject in settled:
                        for (item,) in sessions_db.open_items_on(w, subject):
                            self.desk.withdraw(w, item, "settled")
                await self.write(save)
                for subject in settled:
                    self._answers.pop(subject, None)
                if asked:
                    self._answers[ask.subject] = "open"
            self._pools[pid] = pool
            self._look_again(pid, pool)
        if changed:
            self.kick()             # what it admits changed, or why its sessions wait did
        return pool

    def _look_again(self, pid: str, pool: Pool) -> None:
        """Recompute a pool that isn't open when its hold may end by itself:
        at the soonest reset of its windows, when a paid question's answer
        lapses (an allowance's end), or when the founder's paid intent over it
        lapses. An unknown ends when a read lands (the advisory's change)."""
        now_s = self.advisory.now()
        times = [] if pool.state == "open" else [
            *(w.ends for w in pool.windows.values() if w.ends is not None),
            *([when.timestamp()] if pool.state == "paid" and (when := parse_ts(pool.resets_at)) else []),
            *(when.timestamp() for scope, scope_id in (("pool", pid), intents.SPACE)
              if (intent := self._intents.get((scope, scope_id, "paid"))) is not None
              and (when := parse_ts(intent.until)) is not None)]
        ahead = [t for t in times if t > now_s]
        if not ahead:
            self._cancel_timer(f"pool:{pid}")
            return
        self._timer(f"pool:{pid}", min(ahead) - now_s,
                    lambda: self._spawn(self.refresh_pools([pid]), f"storm-pool:{pid}"))

    async def _halt_pool(self, pid: str) -> list[Halted]:
        """The paid gate holds the pool on known facts: each of its live
        sessions is halted (``halt``, by the engine), and a turn a halt cut
        short leaves its session one held note saying so, which arrives
        once the pool admits work again."""
        sessions = [s for s, live in self._live.items() if live.pool == pid and s not in self._halting]
        if not sessions:
            return []
        self._halting.update(sessions)
        try:
            done = await asyncio.gather(*(self.halt(s, reason=PAID_HALT, by=ENGINE) for s in sessions),
                                        return_exceptions=True)
        finally:
            self._halting.difference_update(sessions)
        halted: list[Halted] = []
        for session_id, result in zip(sessions, done):
            if isinstance(result, BaseException):
                log.error("storm: halting %s at its pool's paid-usage hold failed: %r", session_id, result)
            else:
                halted.append(result)
        cut = [h for h in halted if h.interrupted and h.turn_id]
        if cut:
            def note(w: Writes) -> None:
                for h in cut:
                    text = RESUME_NOTE.format(step=last_step(w.tx.conn, h.turn_id), why=PAID_HALTED)
                    w.wake(h.session_id, Wake(id=f"paid:{h.turn_id}", text=text, reason="paid", origin="system"))
            await self.write(note)
        log.warning("storm: pool %s is held at paid usage (%s); %d session(s) halted", pid,
                    self._pools[pid].reason, len(halted))
        return halted

    def _pool_lock(self, pool_id: str) -> asyncio.Lock:
        """The lock each recompute of ``pool_id`` and its write hold."""
        lock = self._pool_locks.get(pool_id)
        if lock is None:
            lock = self._pool_locks[pool_id] = asyncio.Lock()
        return lock
