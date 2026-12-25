"""The session engine: runs every storm session end to end (design ch 07).

It speaks only the runtime contract and never names an agent: per-runtime
differences reach it through each runtime's feature list.

Public API (what the surface packages call):

* ``create_session(spec, agent=, role=, preset=, …)`` → the session id;
* ``deliver(session_id, wake, …)`` queues an input (idempotent by the wake's
  id) and the engine admits it;
* ``stop(session_id, by=)`` stops the running turn and its sub-agents;
  ``stop_run(session_id, native_run_id, by=)`` stops one sub-agent;
* ``halt(session_id, reason=, by=)`` ends everything the session runs:
  interrupt, release, then every process carrying its marker;
* ``held(meta)`` / ``holding(chain)``: the founder's stop or pause over a
  session, from the engine's snapshot of the intents (``records.intents``),
  which a commit listener keeps, so admission never waits on the store;
  ``active(session_ids)``: those with a process a halt has to end;
* ``update(session_id, model=, effort=, permission_mode=)``;
* ``pause(session_id, reason=)`` / ``resume(session_id)``: the loop
  breaker's hold, no new turns;
* ``subscribe(listener)`` / ``unsubscribe(listener)`` for the stream
  (``ports.Listener``; ``boot(listeners=…)`` registers before admission);
  ``boot(preparers=…)`` for what a process needs on disk (``ports.Preparer``);
  ``boot(checks=…)`` for what looks at a session's folder before each turn
  (``ports.TurnCheck``); ``boot(notes=…)`` for what a new turn's input
  starts with (``ports.TurnNote``);
* ``deliver_decision(…)`` for the review queue;
* ``pool(agent, account)``: an account's pool as it stands now, computed
  from the space advisory's facts, the founder's ``paid`` intent and the
  clock (``admission.standing``); ``refresh_pools(…)`` recomputes pools
  and halts the live sessions of each the paid gate holds (the threshold
  watcher, which the advisory's changes drive); ``admits_background(agent)``
  for a model call outside any session;
* ``status()``, ``list_sessions(…)``, ``get_session(…)``, ``runtime(…)``,
  ``live_progress(…)`` for the routes.

One owner per change: a session's process events are recorded by its pump
(``session.LiveSession``); operations on a session (attach, send, stop,
update, release) hold its lock; everything else here runs on the event loop
and writes through the store, one transaction per change, the store's seq
being the order. No polling: admission runs when something changes (a wake, a
turn's end, a pool change, a timer). The daily retention prune
(``store.retention``, ch 08 §6) runs here too, so it starts and stops with
the engine and only ever prunes the store this engine holds the lock of.

Bounds on retry loops (not caps on work, §0.17): a session whose turn failed
on a retryable error or whose CLI died, or whose process could not start,
waits 1, 2, 4 … 60 s (jittered) before the next try, the delay growing until
a turn completes; a non-retryable failure to start waits for the person's
next message; a wake is handed back at most ``MAX_REDELIVERIES`` times.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections import deque
from dataclasses import replace
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from app.db.repositories import sessions as sessions_db
from services import advisory as space_advisory
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm import composio, redact
from services.cowork_agent.storm.control import marker
from services.cowork_agent.storm.engine import admission, records
from services.cowork_agent.storm.engine.admission import Pool, Wait
from services.cowork_agent.storm.engine.admitting import Admitting, _Backoff
from services.cowork_agent.storm.engine.catalog import Catalog, Catalogs
from services.cowork_agent.storm.engine.common import ID_HEX, _epoch_of
from services.cowork_agent.storm.engine.decisions import Decisions
from services.cowork_agent.storm.engine.model import (
    PRIORITY_RANK, ROLES, IntentRefused, SessionNotFound, SessionRefused, Unsupported, Wake, WouldStopRuns,
)
from services.cowork_agent.storm.engine.places import project_of
from services.cowork_agent.storm.engine.pools import Pools
from services.cowork_agent.storm.engine.ports import (
    Clock, Listener, LoopClock, NoReviewDesk, Preparer, ReviewDesk, Timer, TurnCheck, TurnNote, Writes, iso,
)
from services.cowork_agent.storm.engine.process_events import ProcessEvents
from services.cowork_agent.storm.engine.session import LiveSession, Meta, native, report_rows
from services.cowork_agent.storm.engine.specs import spec_from_json, spec_to_json
from services.cowork_agent.storm.engine.stopping import Stopping
from services.cowork_agent.storm.engine.turn_input import _admit, _changed, _runs_an_interrupt_stops, runtime_package
from services.cowork_agent.storm.engine.views import Views
from services.cowork_agent.storm.records import intents
from services.cowork_agent.storm.records.intents import Intent
from services.cowork_agent.storm.review.paths import declared_project_config_paths
from services.cowork_agent.storm.runs import records as run_records
from services.cowork_agent.storm.runs.live import Progress
from services.cowork_agent.storm.store import EngineLock, RecoveryReport, Store, StoredEvent, retention
from services.cowork_agent.storm.store.recovery import own_work
from services.periodic import run_forever
from utils.commands import reap_orphan, spawn_stream

# Also reached through this module.
from services.cowork_agent.storm.engine.admitting import (  # noqa: F401
    MAX_FAILED_STARTS, NOTE_WAIT_S, NOW_BECAME_ADD, RETRY_FIRST_S, RETRY_JITTER, RETRY_MAX_S, TOKEN_BYTES,
)
from services.cowork_agent.storm.engine.pools import (  # noqa: F401
    DEFAULT_ACCOUNT, ENGINE, PAID_HALT, PAID_HALTED, pool_account, pool_agent, pool_id, RUNTIME_READ_S,
    RUNTIME_RECHECK_S,
)
from services.cowork_agent.storm.engine.process_events import (  # noqa: F401
    IDLE_RELEASE_S, RUNS_INTERVAL_S, STORE_FAILED, STORE_RETRY_S,
)
from services.cowork_agent.storm.engine.stopping import HALT_GRACE_S  # noqa: F401
from services.cowork_agent.storm.engine.turn_input import _input, BACKGROUND, steered  # noqa: F401
from services.cowork_agent.storm.engine.views import BUSY_STATES  # noqa: F401

log = logging.getLogger(__name__)

#: How many recent latencies ``status()`` summarises.
LATENCY_SAMPLES = 200
#: How long shutdown waits for every session's process to close, then for the
#: engine's other tasks (index rows, reaping) to finish.
#: Storm's whole shutdown, held calls parked first. restart.sh sends SIGKILL
#: 10 s after SIGTERM, and server.py stops telemetry and its own tasks after
#: storm, so storm keeps well inside that; what a slow close leaves running,
#: the next boot's recovery stops.
SHUTDOWN_BUDGET_S = 6.0

RuntimeLoader = Callable[[str], "c.Runtime | None"]


class Engine(Pools, Admitting, Decisions, Stopping, ProcessEvents, Views):
    def __init__(self, store: Store, lock: EngineLock, *, runtimes: RuntimeLoader, providers: Sequence[str],
                 desk: ReviewDesk | None = None, clock: Clock | None = None,
                 xo_ports: frozenset[int] = frozenset(), listeners: Iterable[Listener] = (),
                 preparers: Iterable[Preparer] = (), checks: Iterable[TurnCheck] = (),
                 notes: Iterable[TurnNote] = (), spawner=spawn_stream,
                 advisory: space_advisory.Advisory | None = None) -> None:
        self.store = store
        self.lock = lock
        #: This Space in the process marker (``control.marker``): its store's path.
        self.space = marker.space_of(store.path)
        self.desk: ReviewDesk = desk or NoReviewDesk()
        self.clock: Clock = clock or LoopClock()
        #: The space advisory, told what turns see (usage, each turn's numbers, each session's
        #: process), naming each account its way (agent, account label); its calls do no I/O and
        #: never raise.
        self.advisory = advisory or space_advisory.current()
        self.xo_ports = xo_ports
        self.catalogs = Catalogs()              # each runtime's last good catalog, for effort labels
        self.project_config_paths: tuple[str, ...] = ()
        self.main_checkout_config_paths: tuple[str, ...] = ()
        self._runtimes = runtimes
        self._providers = tuple(providers)
        self._spawner = spawner
        self._listeners: list[Listener] = list(listeners)
        self._preparers: tuple[Preparer, ...] = tuple(preparers)
        self._checks: tuple[TurnCheck, ...] = tuple(checks)
        self._notes: tuple[TurnNote, ...] = tuple(notes)
        self._live: dict[str, LiveSession] = {}
        self._metas: dict[str, Meta] = {}
        #: Each pool as last computed (``_refresh_pool``), its row and ``pool``
        #: event written when its state, reset or reason changes; at start,
        #: as the store last had it.
        self._pools: dict[str, Pool] = {}
        #: One lock per pool around each recompute and the write it makes, so
        #: two never record the same change twice or out of order.
        self._pool_locks: dict[str, asyncio.Lock] = {}
        #: Each pool's windows as last known, by name, until their reset: the
        #: lower bound that stands once the advisory's fact has aged out.
        self._last: dict[str, dict[str, admission.Seen]] = {}
        self._overloaded: set[str] = set()                   # pools whose service was overloaded (warn)
        #: The founder's answers to paid questions, by subject (``paid:<pool>:<reset>``):
        #: ``open``, ``continue`` or ``wait``; loaded at start, then kept as they commit.
        self._answers: dict[str, str] = {}
        self._halting: set[str] = set()                      # sessions the paid gate is halting now
        self._unwatch: Callable[[], None] | None = None      # the advisory's change listener
        self._deciding: set[str] = set()                     # review items whose decision is being written
        self._paused: dict[str, str] = {}                    # session → why it takes no new turns
        self.held_pauses: set[str] = set()                   # pause reasons only resume(lifting=reason) lifts
        #: The founder's intents, as the store has them (``records.intents``):
        #: loaded at start, then kept by the commit listener from each
        #: ``intent`` event, so admission reads them without waiting on the store.
        self._intents: dict[intents.Key, Intent] = {}
        self._admitting: set[str] = set()
        self._starting = 0
        self._next_spawn = 0.0
        self._backoff: dict[str, _Backoff] = {}
        self._survivors: set[str] = set()
        self._queued: dict[str, Wait] = {}                   # cold session → what it waits for
        # Items whose call is gone but the review queue couldn't park: their
        # sessions are held as if parked (fail closed) until the item is
        # decided, withdrawn or expires, or the person writes.
        self._unparked: dict[str, set[str]] = {}
        self._store_failed: set[str] = set()                 # closed on a failed write; held until settled
        self._unavailable: dict[str, tuple[str, str]] = {}   # agent → (the runtime fact it lacks, why)
        self._checking: set[str] = set()
        self._timers: dict[str, Timer] = {}
        self._wakeup = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self._loops: list[asyncio.Task] = []
        self._wake_to_start: deque[float] = deque(maxlen=LATENCY_SAMPLES)
        self._first_token: deque[float] = deque(maxlen=LATENCY_SAMPLES)
        self._closing = False

    # ── life ─────────────────────────────────────────────────────────────

    async def start(self, report: RecoveryReport) -> None:
        """After boot recovery: load the pools as stored, the pauses and the
        founder's answers on paid usage, hear the space advisory's changes,
        park the calls the restart left held (through the review queue),
        hold back sessions whose process survived recovery (a second process
        would fight it), and admit what recovery requeued."""
        self.store.on_commit(self._committed)
        marker.forget_own(self.space)
        self.project_config_paths = tuple(sorted({*self._every_runtimes("project_config_paths"),
                                                  *declared_project_config_paths()}))
        self.main_checkout_config_paths = self._every_runtimes("main_checkout_config_paths")
        # What storm stores is redacted of the CLIs' credentials, and so are
        # the logs of storm and of its runtimes (ch 16 §3).
        redact.watch_env(self._every_runtimes("auth_env"))
        redact.redact_logs(runtime_package(rt) for rt in self._available_runtimes())
        await asyncio.to_thread(composio.redact_token)

        def load(conn) -> tuple[list, list, list, dict, dict]:
            return (sessions_db.pool_rows(conn),
                    sessions_db.sessions_with_procs(conn),
                    sessions_db.paused_sessions(conn),
                    intents.load(conn),
                    dict(sessions_db.answers_by_subject(conn, admission.PAID_SUBJECT)))
        pools, survivors, paused, self._intents, self._answers = await self.store.read(load)
        self._pools = {pid: Pool(pid, state, resets_at) for pid, state, resets_at in pools}
        self._unwatch = self.advisory.live_usage.on_change(self._usage_changed)
        self._paused = dict(paused)
        self._survivors = {r[0] for r in survivors}
        await self._move_stranded()
        await self._park_restarted(report.calls_parked)
        if report.sessions_fenced:
            self._spawn(self._reconcile_restarted(report.sessions_fenced), "storm-runs-restart")
        for session_id in sorted(self._survivors & set(report.sessions_to_rekick)):
            log.warning("storm: not re-admitting %s: a process recovery could not stop may still run for it",
                        session_id)
            await self._say_held_back(session_id)
        self._loops = [asyncio.create_task(self._admission_loop(), name="storm-admission"),
                       asyncio.create_task(run_forever("storm retention prune", self._prune,
                                                       interval_s=lambda: retention.PRUNE_INTERVAL_S,
                                                       startup_delay_s=retention.PRUNE_FIRST_S, logger=log),
                                           name="storm-retention")]
        if self._pools:
            self._spawn(self.refresh_pools(list(self._pools)), "storm-pools")
        self.kick()

    async def _move_stranded(self) -> None:
        """Wakes still queued for a retired session (answers that reached a
        replaced coordinator before every wake went through ``Writes.wake``)
        move to its live successor, each with a ``wake.moved`` event, and go
        with its next input. Every boot looks; after the first, nothing is
        left to move. Then a retired session still ``queued`` goes cold:
        nothing admits a retired session, so it waits for nothing (an older
        build retired some without ending their wait)."""
        def move(w: Writes) -> tuple[list[str], list[str]]:
            stranded = [r[0] for r in sessions_db.stranded_sessions(w)]
            moved = [wake_id for old in stranded for wake_id in w.move_queued(old)]
            return moved, records.end_retired_waits(w)
        moved, cold = await self.write(move)
        if moved:
            log.info("storm: %d wake(s) queued for retired sessions moved to their successors: %s", len(moved), moved)
        if cold:
            log.info("storm: %d retired session(s) still queued went cold: %s", len(cold), cold)

    def _available_runtimes(self) -> list[c.Runtime]:
        return [rt for name in self._providers if (rt := self._runtimes(name)) is not None]

    def _every_runtimes(self, feature: str) -> tuple[str, ...]:
        """The union of a values-only feature over every runtime this
        server has: a thread's checkout is watched for every CLI's config,
        and every CLI's credentials are redacted, whichever CLI runs it
        (ch 16 §2.1, §3)."""
        return tuple(sorted({p for rt in self._available_runtimes()
                             for p in rt.features().features.get(feature, c.FeatureSupport()).values}))

    def background_loops(self) -> list[asyncio.Task]:
        return list(self._loops)

    async def shutdown(self) -> None:
        """Stop admitting, release every process (a turn it ends is handed
        back, a held call is parked), and let go of the store and the lock."""
        self._closing = True
        if self._unwatch is not None:
            self._unwatch()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SHUTDOWN_BUDGET_S

        def left() -> float:
            return max(0.0, deadline - loop.time())

        async def within(step: str, work: Awaitable[Any]) -> None:
            try:
                await asyncio.wait_for(work, left())
            except asyncio.TimeoutError:
                log.error("storm: shutdown's %s ran past its %s s budget; the next boot's recovery settles what "
                          "is left", step, SHUTDOWN_BUDGET_S)
        for task in self._loops:
            task.cancel()
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
        admissions = [t for t in self._tasks if t.get_name().startswith("storm-admit")]
        for task in admissions:
            task.cancel()
        await within("admission", asyncio.gather(*self._loops, *admissions, return_exceptions=True))
        lives = list(self._live.values())
        # Held calls first: parked, their decision comes back as a grant and a wake however the close goes.
        await within("parking", asyncio.gather(*(live.park_held() for live in lives), return_exceptions=True))
        await within("closing", asyncio.gather(*(live.close("shutdown") for live in lives), return_exceptions=True))
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=left())
            for task in list(self._tasks):
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.store.close()
        self.lock.release()

    # ── the public API ───────────────────────────────────────────────────

    def subscribe(self, listener: Listener) -> None:
        self._listeners.append(listener)

    async def features(self, session_id: str) -> c.FeatureList:
        """The feature list of the runtime the session runs on."""
        return (await self.session_runtime(session_id)).features()

    async def session_runtime(self, session_id: str) -> c.Runtime:
        """The runtime the session runs on (``SessionRefused`` no_runtime when
        this server has none for its agent)."""
        return self._runtime_or_refuse((await self.meta(session_id)).agent)

    def live_progress(self, session_id: str) -> dict[str, Progress]:
        """What each of the session's working sub-agents last reported, by
        its native id (empty when no process runs it)."""
        live = self._live.get(session_id)
        return dict(live.live_runs.progress) if live is not None else {}

    def runtime(self, agent: str) -> c.Runtime | None:
        """``agent``'s storm runtime in this server, or None when it has none."""
        return self._runtimes(agent)

    def held(self, meta: Meta) -> Intent | None:
        """The founder's stop or pause holding over the session now."""
        return self.holding(intents.scope_chain(meta))

    def holding(self, chain: Sequence[intents.Scope]) -> Intent | None:
        """The founder's stop or pause holding over the scopes ``chain`` now,
        from the engine's snapshot (no store read)."""
        return intents.run_state(chain, self._intents, self.clock.time())

    def turn_over(self, session_id: str, epoch: int) -> bool:
        """Did the agent end its running turn itself (``no_reply_needed``)?
        Then comms refuses that process's calls until its next turn."""
        live = self._live.get(session_id)
        return live is not None and live.epoch == epoch and live.turn_over

    def active(self, session_ids: Iterable[str]) -> list[str]:
        """Of these sessions, those with a process, or one being started or
        sent to now: what a halt has to end."""
        return [s for s in session_ids if s in self._live or s in self._admitting]

    def running(self, agent: str) -> list[str]:
        """The sessions with a process of ``agent`` now: what uninstalling it would stop."""
        return [sid for sid, live in self._live.items() if live.meta.agent == agent]

    async def admits_background(self, agent: str) -> bool:
        """May work nobody waits for (a model call outside any session, such
        as a thread's summary) call ``agent``'s model now? Only while the
        pool of the account it would run on admits ``later`` work: never
        while it is closed, held by the paid gate or near its limit. Such
        work starts outside admission, so this is its pool's gate; its
        caller checks the founder's stop or pause on its scope
        (``holding``)."""
        pool = await self._refresh_pool(await self._current_pool(agent))
        return pool.admits(PRIORITY_RANK["later"])

    def unsubscribe(self, listener: Listener) -> None:
        with contextlib.suppress(ValueError):
            self._listeners.remove(listener)

    async def create_session(self, spec: c.SessionSpec, *, agent: str, role: str, preset: str,
                             chat_id: str | None = None, thread_ts: str | None = None,
                             requires: Iterable[str] = (),
                             also: Callable[[Writes, str], None] | None = None) -> str:
        """A new cold session on ``agent`` for life (ch 10 §3.1). ``spec``
        comes ready from the caller's preset; ``requires`` lists features that
        must be enforced by the CLI or the host (ch 10 §9; ch 01 §6). ``also``
        runs in the same transaction, given the new id. ``IntentRefused``
        where the founder stopped or paused the chat (or the Space)."""
        if role not in ROLES:
            raise SessionRefused("bad_role", f"A session's role is one of {', '.join(sorted(ROLES))}, not {role!r}.")
        runtime = self._runtimes(agent)
        if runtime is None:
            raise SessionRefused("no_runtime", f"{agent} has no storm runtime, so storm can't run its sessions.")
        requires = tuple(requires)
        try:
            report = _admit(runtime, spec, requires, agent)
        except c.SpecRefused as exc:
            raise SessionRefused("spec_refused", exc.message) from exc
        session_id = f"cse_{uuid.uuid4().hex[:ID_HEX]}"
        spec_json, report_json = spec_to_json(spec), json.dumps(report_rows(report))
        pool = await self._current_pool(agent)
        now_s = self.clock.time()

        def create(w: Writes) -> None:
            # The one seam every creator goes through (threads, job runs, a
            # Move, the deploy thread, coordinators, plain chats): nothing new
            # starts where the founder stopped or paused (w2-w3 design §3.5).
            chain = intents.chain(session_id, role=role, chat_id=chat_id, thread_ts=thread_ts)
            if (hold := intents.run_state(chain, intents.load(w.tx.conn), now_s)) is not None:
                raise IntentRefused(hold)
            seq = w.append("session", {"status": "cold", "reason": "created", "agent": agent, "role": role,
                                       "preset": preset}, session_id=session_id, chat_id=chat_id,
                           thread_ts=thread_ts, epoch=0)
            sessions_db.insert_session(w, session_id=session_id, seq=seq, chat_id=chat_id, thread_ts=thread_ts,
                                       role=role, preset=preset, agent=agent, pool=pool, spec=spec_json,
                                       report=report_json, requires=json.dumps(requires), now=w.now)
            if also is not None:
                also(w, session_id)
        await self.write(create)
        return session_id

    async def deliver(self, session_id: str, wake: Wake | Callable[[Writes], Wake], *,
                      confirm_stop_runs: int | None = None, also: Callable[[Writes], None] | None = None,
                      then: Callable[[Writes], None] | None = None) -> bool:
        """Queue ``wake`` in one transaction with ``also``/``then``; False if delivered, IntentRefused if stopped."""
        meta = await self.meta(session_id)
        if isinstance(wake, Wake) and wake.delivery == "now":
            self.refuses_now(session_id, confirm_stop_runs)
            wake = replace(wake, confirmed_runs=confirm_stop_runs)     # the interrupt checks it again (§0.68)

        def queue(w: Writes) -> bool:
            if sessions_db.is_retired(w, meta.id):
                raise SessionRefused("session_retired", f"Session {meta.id} was retired; deliver to its successor.",
                                     status=409)
            if also is not None:
                also(w)
            built = wake if isinstance(wake, Wake) else wake(w)
            inserted = w.wake(meta.id, built)
            if w.refused is not None:       # said to the caller, never dropped silently
                raise IntentRefused(w.refused)
            if inserted and built.origin == "person" and built.id.startswith("msg:"):
                self._person_replied(w, meta.id, built.delivery)
            if then is not None:
                then(w)
            return inserted
        inserted = await self.write(queue)
        if inserted:
            self._clear_hold(session_id)    # a new message retries a session that waited for one
            if session_id in self._survivors:
                self._spawn(self._recheck_survivor(session_id), f"storm-survivor:{session_id}")
        return inserted

    def refuses_now(self, session_id: str, confirm_stop_runs: int | None) -> None:
        """``WouldStopRuns`` when a "send now" would stop the session's live
        background runs (its runtime's interrupt stops them) and the request
        hasn't confirmed their count; ``deliver`` checks it for a ``now``
        wake, and a caller may ask first, before it changes anything."""
        live = self._live.get(session_id)
        if live is None or live.facts.turn is None:
            return
        count = _runs_an_interrupt_stops(live)
        if count and confirm_stop_runs != count:
            raise WouldStopRuns(count)

    async def update(self, session_id: str, *, model: str | None = None, effort: c.Effort | None = None,
                     permission_mode: c.PermissionMode | None = None, clear: tuple[str, ...] = ()) -> dict[str, Any]:
        """Apply checked changes next turn. Only explicit clears remove an override."""
        meta = await self.meta(session_id)
        runtime = self._runtime_or_refuse(meta.agent)
        features = runtime.features().features
        for key, value in (("update.model", model), ("update.effort", effort)):
            if value is not None and not native(features, key):
                raise Unsupported(key, f"{meta.agent} can't change {key.split('.')[1].replace('_', ' ')} "
                                       "on a session.")
        row = await self.store.read(lambda conn: sessions_db.spec_and_requires(conn, session_id))
        spec = spec_from_json(row[0])
        changes = {k: v for k, v in (("model", model), ("effort", effort), ("permission_mode", permission_mode))
                   if v is not None or k in clear}
        catalog = await self._validate(runtime, features, spec, changes)
        reset: dict[str, Any] | None = None
        if catalog is not None and "model" in changes:
            _owner, effort = catalog.resolve(model, effort)         # an alias sends the effort it implies
            carried = effort or (None if "effort" in clear else spec.effort)
            if effort is None and (reset := catalog.reset(model, carried)) is not None:
                carried = reset["to"]                               # the kept effort isn't the new model's: its default
            # The CLI's own-choice row clears the model override; a model that takes no effort clears the effort.
            changes["model"], kept, _takes = catalog.running(model, carried)
            if kept != spec.effort:
                changes["effort"] = kept
        if not changes:
            return await self.get_session(session_id)
        try:
            _admit(runtime, _changed(spec, changes), json.loads(row[1]), meta.agent)
        except c.SpecRefused as exc:
            raise SessionRefused("spec_refused", f"Nothing was changed: {exc.message}") from exc
        self._clear_hold(session_id)
        live = self._live.get(session_id)
        refused: list[c.SupportItem] = []
        async with (live.lock if live else contextlib.nullcontext()):
            if live is not None and live.session is not None and not live.ended:
                now = {"model": changes["model"]} if changes.get("model") is not None else {}
                if any(changes.get(k, "") is None and getattr(spec, k) is not None for k in ("model", "effort")):
                    # A running CLI can only clear overrides by resuming with the new spec.
                    live.pending_effort = None
                    live.respawn = True
                elif changes.get("effort") is not None:
                    if live.idle:
                        now["effort"] = changes["effort"]
                    else:
                        live.pending_effort = changes["effort"]
                if permission_mode is not None and permission_mode != live.spec.permissions.mode:
                    live.respawn = True
                if now:
                    try:
                        report = await live.update(**now)
                        refused = [i for i in report.items if i.support == "refused"]
                    except c.RuntimeFailure as exc:     # the process just ended: the spec applies at its next start
                        log.info("storm: session %s ended during an update (%s); it applies next time",
                                 session_id, exc.message)
            # Resume on the new spec between turns if the live process refused an effort reset.
            reset_refused = reset is not None and any(i.feature == "update.effort" for i in refused)
            applied = {k: v for k, v in changes.items()
                       if f"update.{k}" not in {i.feature for i in refused} or (k == "effort" and reset_refused)}
            if reset_refused and live is not None:
                live.pending_effort = None
                live.respawn = True
            if reset is not None:
                reset["applied"] = "effort" in applied
                # The reset's effort wasn't asked for: its refusal is the reset's, not an update_refused.
                refused = [i for i in refused if i.feature != "update.effort"]
            if applied:
                new = _changed(spec, applied)
                if live is not None:
                    live.spec = new

                def save(w: Writes) -> None:
                    status, epoch = sessions_db.status_and_epoch(w, session_id)
                    sessions_db.set_spec(w, session_id, spec_to_json(new), w.now)
                    w.append("session", {"status": status, "reason": "updated", **applied},
                             **meta.ids.columns(epoch=epoch))
                await self.write(save)
        if live is not None and live.respawn:
            self.became_idle(live)                  # idle now: released at once; else at the turn's end
        if refused:
            raise SessionRefused("update_refused", "; ".join(f"{i.feature}: {i.note}" for i in refused))
        view = await self.get_session(session_id)
        return {**view, "effort_reset": reset} if reset is not None else view

    # ── reads ────────────────────────────────────────────────────────────

    async def meta(self, session_id: str) -> Meta:
        metas = await self._load_metas([session_id])
        if session_id not in metas:
            raise SessionNotFound(session_id)
        return metas[session_id]

    async def _load_metas(self, session_ids: Sequence[str]) -> dict[str, Meta]:
        """What never changes for each session, read once per server life
        (one query for all that aren't known yet)."""
        missing = [s for s in session_ids if s not in self._metas]
        if missing:
            rows = await self.store.read(lambda conn: sessions_db.session_metas(conn, missing))
            projects = await asyncio.to_thread(lambda: [project_of(r[7]).name for r in rows])
            for (*fields, _cwd), project in zip(rows, projects):
                self._metas[fields[0]] = Meta(*fields, project=fields[4] or project)
        return {s: self._metas[s] for s in session_ids if s in self._metas}

    # ── what a LiveSession calls ─────────────────────────────────────────

    async def write(self, fn: Callable[[Writes], Any]) -> Any:
        """One transaction; the sessions it queued wakes for are admitted
        after the commit."""
        now = iso(self.clock.time())

        def run(tx) -> tuple[Any, set[str]]:
            w = Writes(tx, now)
            return fn(w), w.woken
        out, woken = await self.store.write(run)
        if woken:
            self.kick()
        return out

    async def spawn(self, argv, *, cwd: str, env: Mapping[str, str], label: str):
        return await self._spawner(argv, cwd=cwd, env=env, label=label)

    def reap_later(self, handle, key: tuple[int, int]) -> None:
        async def reap() -> None:
            await handle.wait()
            await self.write(lambda w: sessions_db.delete_proc(w, key))
        self._spawn(reap(), f"storm-reap:{key[0]}")

    def ephemeral(self, event: c.Event, epoch: int) -> None:
        for listener in self._listeners:
            try:
                listener.ephemeral(event, epoch)
            except Exception:  # noqa: BLE001 - a listener can't stop the record
                log.exception("storm: a listener failed on %s", type(event).__name__)

    # ── retention (ch 08 §6) ─────────────────────────────────────────────

    async def _prune(self) -> None:
        await retention.prune(self.store, self.lock, now=self.clock.time())

    # ── restarts and survivors ───────────────────────────────────────────

    async def _say_held_back(self, session_id: str, pid: int | None = None) -> None:
        meta = await self.meta(session_id)
        why = (f"a process from before the restart (pid {pid}) may still run for this session, or it may be another "
               "Space's (a copied store names its processes); if it is this Space's, stop it, then send again"
               if pid else "a process from before the restart may still run for this session")
        def say(w: Writes) -> None:
            status, epoch = sessions_db.status_and_epoch(w, session_id)
            w.append("session", {"status": status, "reason": "held_back", "error": why},
                     **meta.ids.columns(epoch=epoch))
        await self.write(say)

    async def _reconcile_restarted(self, session_ids: Sequence[str]) -> None:
        """Boot's run reconcile (ch 14 §2.2), after recovery made every
        working run ``lost``: runs only the CLI's files show are stored too,
        as ``lost``, since their process is gone and nothing says how they
        ended. Only for the process recovery fenced: a session re-admitted
        meanwhile (a new epoch) has a live process whose runs are its own.
        One session at a time; the runtime reads the files off the loop."""
        rows = await self.store.read(lambda conn: sessions_db.native_sessions(conn, session_ids))
        for session_id, native_id, epoch in rows:
            await self._store_lost_runs(await self.meta(session_id), native_id, epoch)

    async def _store_lost_runs(self, meta: Meta, native_id: str, recovered_epoch: int) -> None:
        runtime = self._runtimes(meta.agent)
        if runtime is None or meta.id in self._live:
            return
        try:
            infos = await runtime.list_runs(native_id)
        except c.RuntimeFailure as exc:
            log.info("storm: session %s's runs weren't reconciled after the restart (%s)", meta.id, exc.message)
            return

        def found(w: Writes) -> None:
            if _epoch_of(w, meta.id) == recovered_epoch:
                run_records.found(w, meta.ids, infos, epoch=recovered_epoch, native_id=native_id,
                                  state_of=lambda _run: "lost")
        await self.write(found)

    async def _recheck_survivor(self, session_id: str) -> None:
        """A message for a held-back session: is the old process gone now?"""
        rows = await self.store.read(lambda conn: sessions_db.session_procs(conn, session_id))
        belongs = own_work(self.store)
        left = [(pid, ticks) for pid, ticks in rows if not await reap_orphan(pid, ticks, belongs=belongs)]
        if left:
            await self._say_held_back(session_id, left[0][0])
            return
        await self.write(lambda w: sessions_db.delete_session_procs(w, session_id))
        self._survivors.discard(session_id)
        self.kick()

    # ── plumbing ─────────────────────────────────────────────────────────

    def _committed(self, events: list[StoredEvent]) -> None:
        for event in events:
            if event.type == "intent":
                self._mirror(event.data)
            elif event.type == "review.decided" and str(event.data.get("subject")).startswith(admission.PAID_SUBJECT):
                self._answers[event.data["subject"]] = event.data["decision"]["decision"]   # the founder's answer
            elif event.type == "review.withdrawn":
                self._release_withdrawn(event.data)
            elif event.type == "session" and event.data.get("status") != "queued":
                self._queued.pop(event.session_id, None)    # no longer waiting as it said: a wait says it again
            elif event.type == "comms.call" and event.data.get("ends_turn"):
                # Heard before the call returns, so before the CLI has its result (``Store.write``).
                live = self._live.get(event.session_id)
                if live is not None and live.epoch == event.epoch:
                    live.ended_itself(event.turn_id)
        for listener in self._listeners:
            try:
                listener.committed(events)
            except Exception:  # noqa: BLE001 - a listener can't undo a commit
                log.exception("storm: a listener failed after seq %s", events[-1].seq)

    def _mirror(self, change: Mapping[str, Any]) -> None:
        """Keep the intents' snapshot as the store has them, from one
        committed ``intent`` event (it carries the whole row)."""
        key = (change["scope"], change["scope_id"], change["key"])
        if change["action"] == "clear":
            self._intents.pop(key, None)
        else:
            self._intents[key] = Intent(*key, change["value"], change["until"], change["cites"], change["set_at"])

    def _spawn(self, coro: Awaitable[Any], name: str) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        task.set_name(name)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("storm: task %s failed", task.get_name(), exc_info=task.exception())

    def _timer(self, key: str, delay: float, callback: Callable[[], None]) -> None:
        self._cancel_timer(key)

        def fire() -> None:
            self._timers.pop(key, None)
            callback()
        self._timers[key] = self.clock.call_later(delay, fire)

    def run_later(self, key: str, delay: float, work: Callable[[], Awaitable[Any]]) -> None:
        """Run ``work()`` as an engine task after ``delay`` seconds of the
        engine's clock (a timer shutdown cancels)."""
        self._timer(key, delay, lambda: self._spawn(work(), f"storm-{key}"))

    def _cancel_timer(self, key: str) -> None:
        timer = self._timers.pop(key, None)
        if timer is not None:
            timer.cancel()

    def _runtime_or_refuse(self, agent: str) -> c.Runtime:
        runtime = self._runtimes(agent)
        if runtime is None:
            raise SessionRefused("no_runtime", f"{agent} has no storm runtime in this server.")
        return runtime

    async def _validate(self, runtime: c.Runtime, features: Mapping[str, c.FeatureSupport], spec: c.SessionSpec,
                        changes: Mapping[str, Any]) -> Catalog | None:
        model, effort, mode = (changes.get(k) for k in ("model", "effort", "permission_mode"))
        catalog = None
        carried = "model" in changes and "effort" not in changes and spec.effort is not None
        if model is not None or effort is not None or carried:
            try:
                catalog = await self.catalogs.read(runtime)
            except c.RuntimeFailure as exc:
                raise SessionRefused("runtime_unavailable", exc.message, status=503) from exc
            if model is not None and catalog.model(model) is None:
                raise SessionRefused("unsupported_model", f"{model} isn't one of {runtime.name}'s models: "
                                                          f"{', '.join(sorted(m.id for m in catalog.models))}.")
            if effort is not None and catalog.problem(changes.get("model", spec.model), effort) is not None:
                efforts = catalog.efforts(changes.get("model", spec.model))
                raise SessionRefused("unsupported_effort", f"Effort {effort} isn't offered here: "
                                                           f"{', '.join(efforts) or 'none'}.")
        if mode is not None:
            modes = features.get("permissions.mode", c.FeatureSupport()).values
            if mode not in modes:
                raise SessionRefused("unsupported_permission_mode", f"{mode} isn't a mode of {runtime.name}: "
                                                                    f"{', '.join(modes)}.")
        return catalog
