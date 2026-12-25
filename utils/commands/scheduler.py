"""Manual and fixed-interval commands: the job store and the tick.

Design: docs/superpowers/specs/2026-09-11-command-scheduler-design.md.

An agent registers a command plus an interval and goes away. Something
long-lived (the visualizer watcher, once per tick) calls :func:`tick`, which
launches whatever is due through ``utils.commands`` and harvests whatever
finished. The tick is synchronous, thread-safe and idempotent: state is
written to disk *before* a job is launched, so calling ``tick`` twice with
the same ``now`` starts nothing the second time.

Files, all under ``<quirq state>/scheduler/`` (mode 0600 where supported):

    jobs.json        definitions — written only by registration
    state.json       next_run / last_run / running_since / last_result —
                     written by registration, tick, run_now and read-time harvest
    runs/<id>.jsonl  append-only run history, newest last
and, under ``<quirq state>/logs/scheduler/`` with the other logs:
    <id>.log         the executor's own log of every run (full output,
                     credentials redacted; never capped or rotated — that
                     only happens to the shared commands.log)

Two files, two owners: a re-registration cannot clobber a ``next_run`` and a
tick cannot clobber a definition. The scheduler never imports the watcher
and never imports the visualizer package; it only takes a timestamp.

Two kinds of job (``kind``, absent meaning ``command``, so a command job's
definition and view are exactly what they were before agent jobs). A
``command`` runs its ``CommandSpec`` through the executor. An ``agent`` job
(storm design ch 10 §4.5, ch 12 §9) holds a project chat, a prompt and
optionally the agent, model and effort its runs use; each fire opens a
thread in that chat. ``utils/`` must not import ``services/``, so storm
registers how a fire is run (``set_agent_runner``) at its boot. The runner
hands the fire to storm's event loop and returns a future at once: the tick
never waits for a thread to open. The fire's time is recorded in
``state.json`` before it is handed over, and storm opens at most one thread
per ``(job, fire time)``, so a duplicate tick, a manual run in the same
second and a restart that hands the same fire over again open one thread.

What applies to agent runs: single-flight, while a fire is being opened (a
run's job is to open its thread; the thread then works on its own, so two
runs' threads may work at once). Not the concurrency cap, which counts
command processes: an agent run holds no executor slot, and storm's engine
admits the thread's process. Until storm has registered its runner (it boots
after the watcher's first tick), a due agent job waits, like a job held by
the cap, and a manual run is refused (``AgentJobsUnavailable``).

Storm now runs agent jobs from its own timers and registers no runner: at
each start it copies the agent jobs found here into them and turns them off
here (``hand_over_agent_job``), so their definitions and history stay.
``validate_definition`` and ``first_slot`` still give an agent job's shape
and grid.

This is the scheduling half of the command utility (the executor is the rest
of the package). Its times, its files and the check of a definition are in the
``scheduler_*.py`` files beside it. ``utils/`` sits below ``services/`` and must not import
it; the two environment facts it shares with the services layer — the Quirq
state root and the watcher's tick interval — come from ``utils/runtime_env.py``,
which is also what ``local_state`` and the watcher use. One definition each.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping, Optional

from utils.commands import CommandResult, CommandSpec, run_spec_sync
from utils.commands import scheduler_files
from utils.commands import scheduler_times
from utils.commands.scheduler_definitions import (
    _AGENT_ONLY, _COMMAND_ONLY, PERSON, first_slot, is_agent, _new_id, validate_definition,
)
from utils.commands.scheduler_files import (
    AgentJobsUnavailable, ConcurrencyLimitError, JobRunningError, SchedulerError, UnknownJobError,
    _append_run, log_file, _read_doc, runs_file, state_file, _write_doc,
)
from utils.commands.scheduler_times import advance, parse_stamp, _resolve_now, stamp
from utils.passed_on import pass_on
from utils.runtime_env import logs_dir  # noqa: F401
from utils.runtime_env import scheduler_dir  # noqa: F401
from utils.runtime_env import watcher_tick_interval_seconds as tick_interval_seconds
from utils.safe_read import read_text_guarded

from utils.commands.scheduler_definitions import (  # noqa: F401
    _AGENT_KEYS, _DEFINITION_KEYS, FIELD_MAX, KIND_AGENT, KIND_COMMAND, NAME_MAX, NAME_PATTERN, _NAME_RE,
    PROMPT_MAX, _description, _enabled, _every, _first_run_at, min_every_seconds, _name, _offset_text,
    _validate_agent,
)
from utils.commands.scheduler_files import (  # noqa: F401
    RUN_EVENT_TYPE, SCHEMA, _chmod_private, _empty_doc, _run_line, shape_problem,
)
from utils.commands.scheduler_times import _STAMP  # noqa: F401

#: Names that are set as well as read. They live in the file that owns them, and reading or setting one here
#: reads or sets it there.
pass_on(__name__, {
    scheduler_files: ("jobs_file",),
    scheduler_times: ("now_utc",),
})

logger = logging.getLogger(__name__)
ENV_ENABLED = "XO_SCHEDULER_ENABLED"
ENV_MAX_CONCURRENT = "XO_SCHEDULER_MAX_CONCURRENT"
DEFAULT_MAX_CONCURRENT = 4
OUTPUT_TAIL_CHARS = 2000
#: What an agent run's record keeps of the runner's outcome.
_OUTCOME_KEYS = ("chat_id", "thread_ts", "already", "code", "reason")
#: The statuses an agent run's record takes from the runner's outcome as they are; any other is ``failed``.
_AGENT_STATUSES = ("ok", "skipped")


# ── Configuration (read at call time, like the GitHub poller's switches) ─────

def scheduler_enabled() -> bool:
    raw = (os.getenv(ENV_ENABLED) or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def max_concurrent() -> int:
    raw = (os.getenv(ENV_MAX_CONCURRENT) or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_CONCURRENT
    except ValueError:
        return DEFAULT_MAX_CONCURRENT
    return max(1, value)


def _initial_state(job: Mapping[str, Any], now: datetime) -> dict:
    first = first_slot(job, now)
    return {
        "next_run": stamp(first) if first is not None else None,
        "last_run": None,
        "running_since": None,
        "last_result": None,
    }


# ── In-memory runs ───────────────────────────────────────────────────────────

@dataclass
class _Run:
    job_id: str
    trigger: str
    started_at: datetime
    thread: Optional[threading.Thread] = None
    result: Optional[CommandResult] = None
    finished_at: Optional[datetime] = None
    history_written: bool = False
    future: Optional[Future] = None          # an agent run: its fire being opened by storm
    fire_at: Optional[str] = None

    def ended(self) -> bool:
        if self.future is not None:
            return self.future.done()
        return self.thread is not None and not self.thread.is_alive()


#: How an agent job's fire is run: given the job, the fire's time and its
#: trigger, it hands the fire to storm and returns a future of the outcome
#: (``{"status": "ok", "chat_id", "thread_ts", "already"?}``,
#: ``{"status": "skipped", "reason"}`` while the job's previous run is still
#: working, or ``{"status": "failed", "code", "reason"}``) without waiting for it.
AgentRunner = Callable[[Mapping[str, Any], str, str], Future]

_lock = threading.Lock()
_running: dict[str, _Run] = {}
_agent_runner: Optional[AgentRunner] = None


def reset_state() -> None:
    """Forget in-memory runs and the agent runner. For tests."""
    global _agent_runner
    with _lock:
        _running.clear()
        _agent_runner = None


def set_agent_runner(runner: AgentRunner) -> None:
    """Storm's boot: how this server runs agent jobs from now on."""
    global _agent_runner
    with _lock:
        _agent_runner = runner


def clear_agent_runner(runner: AgentRunner) -> None:
    """Storm's shutdown: agent jobs wait again (a runner registered since stays)."""
    global _agent_runner
    with _lock:
        if _agent_runner is runner:
            _agent_runner = None


def _commands_running() -> int:
    """The executor slots in use: what the concurrency cap counts."""
    return sum(1 for run in _running.values() if run.future is None)


def _view(job: Mapping[str, Any], entry: Optional[Mapping[str, Any]]) -> dict:
    """A job as the API shows it: definition merged flat with its state."""
    entry = entry or {"next_run": None, "last_run": None, "running_since": None, "last_result": None}
    return {**job, **entry, "running": job["id"] in _running}


# ── Registration ─────────────────────────────────────────────────────────────

def create_job(payload: Any, *, now: Optional[datetime] = None, created_by: Optional[Mapping[str, Any]] = None,
               approved_by: Optional[Mapping[str, Any]] = None) -> dict:
    """Register a job. An agent job records who made it (``created_by``,
    the person by default) and, when an agent asked for it, the review item
    the person allowed (``approved_by: {review_id}``): registering the same
    item again returns the job it made, so a registration retried after a
    restart never makes two."""
    definition = validate_definition(payload)
    if is_agent(definition):
        definition["created_by"] = dict(created_by or PERSON)
        definition["approved_by"] = _approval(approved_by)
    elif created_by is not None or approved_by is not None:
        raise ValueError("created_by and approved_by belong to agent jobs")
    now = _resolve_now(now)
    with _lock:
        jobs = _read_doc(scheduler_files.jobs_file())
        state = _read_doc(state_file())
        made = _made_by(jobs["jobs"], definition.get("approved_by"))
        if made is not None:
            return _view(made, state["jobs"].get(made["id"]))
        job_id = _new_id(definition["name"], jobs["jobs"])
        job = {"id": job_id, **definition, "created_at": stamp(now), "updated_at": stamp(now)}
        jobs["jobs"][job_id] = job
        state["jobs"][job_id] = _initial_state(job, now)
        _write_doc(scheduler_files.jobs_file(), jobs)
        _write_doc(state_file(), state)
        return _view(job, state["jobs"][job_id])


def _approval(approved_by: Optional[Mapping[str, Any]]) -> Optional[dict]:
    if approved_by is None:
        return None
    review_id = approved_by.get("review_id")
    if set(approved_by) != {"review_id"} or not isinstance(review_id, str) or not review_id:
        raise ValueError("approved_by is {review_id}: the review item the person allowed")
    return {"review_id": review_id}


def _made_by(jobs: Mapping[str, Any], approval: Optional[Mapping[str, Any]]) -> Optional[dict]:
    if approval is None:
        return None
    return next((job for job in jobs.values()
                 if (job.get("approved_by") or {}).get("review_id") == approval["review_id"]), None)


def get_job(job_id: str) -> dict:
    with _lock:
        job = _read_doc(scheduler_files.jobs_file())["jobs"].get(job_id)
        if job is None:
            raise UnknownJobError(job_id)
        return _view(job, _harvest_for_read()["jobs"].get(job_id))


def list_jobs() -> list[dict]:
    with _lock:
        jobs = _read_doc(scheduler_files.jobs_file())["jobs"]
        state = _harvest_for_read()["jobs"]
        return [_view(jobs[k], state.get(k)) for k in sorted(jobs)]


def update_job(job_id: str, payload: Any, *, now: Optional[datetime] = None) -> dict:
    """Replace the definition, keep the id. A changed interval or anchor
    recomputes ``next_run`` from the new grid; anything else leaves it alone."""
    definition = validate_definition(payload)
    now = _resolve_now(now)
    with _lock:
        jobs = _read_doc(scheduler_files.jobs_file())
        state = _read_doc(state_file())
        old = jobs["jobs"].get(job_id)
        if old is None:
            raise UnknownJobError(job_id)
        dropped = _dropped_keys(old, definition)
        job = {**{k: v for k, v in old.items() if k not in dropped}, **definition, "updated_at": stamp(now)}
        if is_agent(job):
            job.setdefault("created_by", dict(PERSON))
            job.setdefault("approved_by", None)
            if job["prompt"] != old.get("prompt"):
                job["approved_by"] = None       # the person's own words now, not what they allowed
        jobs["jobs"][job_id] = job
        entry = state["jobs"].setdefault(job_id, _initial_state(job, now))
        if not is_agent(job):
            entry.pop("fire", None)     # a fire in flight belongs to the agent job it was
        if (
            definition["every_seconds"] != old.get("every_seconds")
            or definition["first_run_at"] != old.get("first_run_at")
        ):
            entry["next_run"] = _initial_state(job, now)["next_run"]
        _write_doc(scheduler_files.jobs_file(), jobs)
        _write_doc(state_file(), state)
        return _view(job, entry)


def _dropped_keys(old: Mapping[str, Any], definition: Mapping[str, Any]) -> set[str]:
    """What a replaced definition loses of the old one: a disabled record once
    it is enabled again, and, when the kind changes, the old kind's own keys
    (who made an agent job goes with it). Everything else of the old
    definition stays, exactly as a command job's update always kept it."""
    dropped = {"disabled_by"} if definition["enabled"] else set()
    if is_agent(old) and not is_agent(definition):
        dropped |= _AGENT_ONLY
    elif is_agent(definition) and not is_agent(old):
        dropped |= _COMMAND_ONLY
    return dropped


def disable_job(job_id: str, *, by: Mapping[str, Any], now: Optional[datetime] = None,
                chat: Optional[str] = None) -> dict:
    """Disable the job at once, recording who did it (``disabled_by``).
    Already disabled: unchanged, the first record kept. With ``chat``, only
    an agent job still in that chat (a caller that reaches only one chat's
    jobs checked it earlier): one moved since is unknown to that caller."""
    now = _resolve_now(now)
    with _lock:
        jobs = _read_doc(scheduler_files.jobs_file())
        job = jobs["jobs"].get(job_id)
        if job is None or (chat is not None and job.get("chat") != chat):
            raise UnknownJobError(job_id)
        if job.get("enabled", True):
            job = {**job, "enabled": False, "disabled_by": {**by, "at": stamp(now)}, "updated_at": stamp(now)}
            jobs["jobs"][job_id] = job
            _write_doc(scheduler_files.jobs_file(), jobs)
        return _view(job, _harvest_for_read()["jobs"].get(job_id))


def hand_over_agent_job(job_id: str, *, by: Mapping[str, Any], now: Optional[datetime] = None) -> dict:
    """An agent job storm has moved to its own timers (where it runs from
    now on): turned off here, recording who (``by``, unless it was off
    already), and its fire in flight forgotten, since storm opened it. Its
    definition and history stay. Calling it again changes nothing."""
    now = _resolve_now(now)
    with _lock:
        jobs = _read_doc(scheduler_files.jobs_file())
        job = jobs["jobs"].get(job_id)
        if job is None or not is_agent(job):
            raise UnknownJobError(job_id)
        if job.get("enabled", True):
            job = {**job, "enabled": False, "disabled_by": {**by, "at": stamp(now)}, "updated_at": stamp(now)}
            jobs["jobs"][job_id] = job
            _write_doc(scheduler_files.jobs_file(), jobs)
        state = _harvest_for_read()
        entry = state["jobs"].get(job_id)
        if entry is not None and (entry.get("fire") or entry.get("running_since")):
            entry.pop("fire", None)
            entry["running_since"] = None
            _write_doc(state_file(), state)
        return _view(job, entry)


def delete_job(job_id: str) -> None:
    """Remove definition and state. ``runs/`` and ``logs/`` are kept. A run in
    progress finishes on its own; its record still lands in ``runs/``."""
    with _lock:
        jobs = _read_doc(scheduler_files.jobs_file())
        if job_id not in jobs["jobs"]:
            raise UnknownJobError(job_id)
        del jobs["jobs"][job_id]
        state = _harvest_for_read()
        state["jobs"].pop(job_id, None)
        _write_doc(scheduler_files.jobs_file(), jobs)
        _write_doc(state_file(), state)


def list_runs(job_id: str, limit: int = 20) -> list[dict]:
    """The last ``limit`` run records, newest first."""
    with _lock:
        if job_id not in _read_doc(scheduler_files.jobs_file())["jobs"]:
            raise UnknownJobError(job_id)
        _harvest_for_read()
    try:
        lines = read_text_guarded(runs_file(job_id), max_bytes=None).splitlines()
    except FileNotFoundError:
        return []
    records: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a torn line; the rest of the history is still good
    return list(reversed(records[-max(1, int(limit)):]))


# ── Launch and harvest ───────────────────────────────────────────────────────

def _launch(job: Mapping[str, Any], trigger: str, now: datetime) -> None:
    """Start the job's thread. Lock held; state.json already says it is running.

    The thread calls the executor's synchronous runner, which enforces the
    timeout and never raises; the try/except is belt and braces so a bug in
    the runner can never leave a run without a result.
    """
    job_id = str(job["id"])
    # The log destination is part of the spec (`run_spec_sync` forwards only
    # capture options), so build one spec that carries the command and its log.
    spec = CommandSpec.from_json(
        {**job["command"], "log_path": str(log_file(job_id)), "log_label": job_id}
    )
    run = _Run(job_id=job_id, trigger=trigger, started_at=now)

    def target() -> None:
        try:
            run.result = run_spec_sync(spec)
        except Exception as exc:  # noqa: BLE001
            run.result = CommandResult(
                argv=spec.argv, returncode=-1, output=f"[exception] {exc}",
                duration_seconds=0.0, exception=str(exc),
            )
        run.finished_at = scheduler_times.now_utc()

    run.thread = threading.Thread(target=target, name=f"scheduler:{job_id}", daemon=True)
    _running[job_id] = run
    try:
        run.thread.start()
    except Exception as exc:
        del _running[job_id]
        raise SchedulerError(f"{job_id} could not start its command thread: {exc}") from exc


def _dispatch(job: Mapping[str, Any], fire: Mapping[str, str], now: datetime) -> None:
    """Hand an agent job's fire to storm. Lock held; state.json already holds
    the fire (``entry["fire"]``), so a restart hands it over again."""
    job_id = str(job["id"])
    runner = _agent_runner
    if runner is None:
        raise AgentJobsUnavailable("agent jobs run on storm, which isn't running in this server yet; try again once "
                                   "it has started")
    run = _Run(job_id=job_id, trigger=fire["trigger"], started_at=now, fire_at=fire["at"])
    try:
        run.future = runner(dict(job), fire["at"], fire["trigger"])
    except Exception as exc:  # noqa: BLE001 - the loop is gone (the server is stopping)
        raise SchedulerError(f"{job_id} could not hand its run to storm: {exc}") from exc
    _running[job_id] = run


def _status_of(result: CommandResult) -> str:
    if result.ok:
        return "ok"
    if result.timed_out:
        return "timed_out"
    if result.binary_missing:
        return "missing_binary"
    if result.exception is not None:
        return "error"
    return "failed"


def _record(run: _Run) -> dict:
    if run.future is not None:
        return _agent_record(run)
    result = run.result or CommandResult(argv=[], returncode=-1, output="[no result]",
                                         duration_seconds=0.0, exception="no result")
    return {
        "started_at": stamp(run.started_at),
        "finished_at": stamp(run.finished_at or scheduler_times.now_utc()),
        "trigger": run.trigger,
        "status": _status_of(result),
        "returncode": result.returncode,
        "duration_seconds": round(result.duration_seconds, 3),
        "output_tail": result.output[-OUTPUT_TAIL_CHARS:],
    }


def _agent_record(run: _Run) -> dict:
    """An agent run's history line: the thread its fire opened, or why it
    couldn't."""
    try:
        outcome = run.future.result()
    except Exception as exc:  # noqa: BLE001 - storm's runner answers with an outcome; anything else is a bug there
        outcome = {"status": "failed", "code": "error", "reason": f"the run raised {type(exc).__name__}"}
    if not isinstance(outcome, Mapping):
        outcome = {"status": "failed", "code": "error", "reason": "the run gave no outcome"}
    return {
        "started_at": stamp(run.started_at), "finished_at": stamp(scheduler_times.now_utc()), "trigger": run.trigger,
        "fire_at": run.fire_at, "status": outcome["status"] if outcome.get("status") in _AGENT_STATUSES else "failed",
        **{k: outcome[k] for k in _OUTCOME_KEYS if outcome.get(k) is not None},
    }


def _harvest(state: dict) -> list[str]:
    """Record every run that has ended. Lock held. An agent run cancelled
    before its thread opened (the server stopped) records nothing: its fire
    stays in state.json and is handed over again. A server that stops between
    a fire's history line and clearing it from state.json hands it over again
    too: storm finds the thread it opened, and the fire gets a second line
    saying so (``already``), never a second thread."""
    finished: list[str] = []
    for job_id, run in list(_running.items()):
        if not run.ended():
            continue
        if run.future is not None and run.future.cancelled():
            del _running[job_id]
            continue
        record = _record(run)
        if not run.history_written:
            _append_run(job_id, record)
            run.history_written = True
        entry = state["jobs"].get(job_id)
        if entry is not None:  # deleted mid-run: history is kept, state is gone
            entry["last_run"] = record["started_at"]
            entry["last_result"] = record
            entry["running_since"] = None
            entry.pop("fire", None)
            # Release the result only after both durable copies exist. If
            # state replacement fails, retry it on the next read/tick without
            # appending the same history row again.
            _write_doc(state_file(), state)
        del _running[job_id]
        finished.append(job_id)
    return finished


def _sweep(state: dict, now: datetime) -> list[str]:
    """A job the file says is running but this process is not tracking was
    running when the server stopped. Record it as lost and clear it. Runs
    every tick, so it needs no startup hook. Lock held."""
    lost: list[str] = []
    for job_id, entry in state["jobs"].items():
        # An agent fire in flight is not lost: the tick hands it over again.
        if entry.get("running_since") and job_id not in _running and not entry.get("fire"):
            record = {
                "started_at": entry["running_since"], "finished_at": stamp(now),
                "trigger": None, "status": "lost", "returncode": None,
                "duration_seconds": None, "output_tail": "",
                "reason": "the server stopped while this run was in progress",
            }
            _append_run(job_id, record)
            entry["last_run"] = record["started_at"]
            entry["running_since"] = None
            entry["last_result"] = record
            lost.append(job_id)
    return lost


def _harvest_for_read() -> dict:
    """Refresh results without launching jobs, including with the watcher off.

    Lock held. Reads and run_now share this so a completed run immediately
    frees its slot and every result is persisted before another run starts.
    """
    state = _read_doc(state_file())
    finished = _harvest(state)
    lost = _sweep(state, scheduler_times.now_utc())
    if finished or lost:
        _write_doc(state_file(), state)
    return state


# ── The tick ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class TickReport:
    """What one tick did. Ids only — nothing from a job's output."""

    enabled: bool = True
    started: list[str] = field(default_factory=list)
    finished: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    lost: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def quiet(self) -> bool:
        return not (self.started or self.finished or self.skipped
                    or self.deferred or self.lost or self.errors)

    def as_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "started": list(self.started), "finished": list(self.finished),
            "skipped": list(self.skipped), "deferred": list(self.deferred),
            "lost": list(self.lost), "errors": list(self.errors),
        }


def _consider(job: Mapping[str, Any], state: dict, now: datetime, report: TickReport) -> bool:
    """Decide one job. Returns True when ``state`` changed in memory and still
    needs writing (a launch writes the file itself, before the process
    exists, and returns False). Lock held."""
    job_id = str(job["id"])
    agent = is_agent(job)
    if agent and job_id not in _running and (state["jobs"].get(job_id) or {}).get("fire"):
        return _hand_over_again(job, state, now, report)
    once = job.get("every_seconds") is None
    if not job.get("enabled", True) or (once and not job.get("first_run_at")):
        return False  # disabled, or manual only
    entry = state["jobs"].get(job_id)
    if entry is None:
        # Added to jobs.json by hand: adopt it, first run one interval out.
        state["jobs"][job_id] = _initial_state(job, now)
        return True
    if once and not entry.get("next_run"):
        return False  # a one-time job that has run: it waits for Run now or a new time
    try:
        next_run = parse_stamp(entry["next_run"])
    except (KeyError, TypeError, ValueError):
        entry.update(_initial_state(job, now))
        return True
    if now < next_run:
        return False
    if once:
        following = None
        fire_at = next_run
        if job_id in _running or _held(agent):
            # A one-time run is never skipped, only delayed: next_run stays
            # due until a runner is free.
            report.deferred.append(job_id)
            return False
    else:
        every = int(job["every_seconds"])
        if job_id in _running:
            record = {
                "started_at": stamp(now), "finished_at": stamp(now), "trigger": "schedule",
                "status": "skipped", "returncode": None, "duration_seconds": None,
                "output_tail": "", "reason": "previous run still in progress",
            }
            _append_run(job_id, record)
            entry["last_result"] = record
            entry["next_run"] = stamp(advance(next_run, every, now))
            report.skipped.append(job_id)
            return True
        if _held(agent):
            report.deferred.append(job_id)  # next_run untouched: still due next tick
            return False
        following = advance(next_run, every, now)
        # Missed slots collapse into one run: the latest slot that is due.
        fire_at = following - timedelta(seconds=every)
    entry["running_since"] = stamp(now)
    entry["next_run"] = stamp(following) if following is not None else None
    if agent:
        entry["fire"] = {"at": stamp(fire_at), "trigger": "schedule"}
    _write_doc(state_file(), state)  # on disk BEFORE the process exists (idempotency)
    try:
        if agent:
            _dispatch(job, entry["fire"], now)
        else:
            _launch(job, "schedule", now)
    except Exception as exc:  # noqa: BLE001 — a hand-edited definition the executor refuses
        report.errors.append(f"{job_id}: {exc}")
        if agent:
            # Storm's loop refused it (the server is stopping): the fire stays
            # in state.json and is handed over again, never lost.
            return False
        entry["running_since"] = None
        return True
    report.started.append(job_id)
    if once:
        return False
    tick = tick_interval_seconds()
    if every < tick:
        # Registered under a faster tick, then the watcher was slowed down:
        # the job still runs, once per tick, with its missed slots collapsed.
        # Said once per launch (not per tick) so the heartbeat shows it
        # without flooding the log.
        report.errors.append(
            f"{job_id}: every_seconds={every} is shorter than the watcher tick "
            f"interval ({tick:g}s); running once per tick instead"
        )
    return False


def _held(agent: bool) -> bool:
    """Whether a due job of this kind waits: a command for a free executor
    slot, an agent job for storm's runner."""
    return _agent_runner is None if agent else _commands_running() >= max_concurrent()


def _hand_over_again(job: Mapping[str, Any], state: dict, now: datetime, report: TickReport) -> bool:
    """A fire state.json holds but no run here is opening: the server stopped
    before it was harvested. Storm opens one thread per fire, so handing it
    over again opens it if it never was and finds it if it was. A fire is
    honoured even if its job was disabled since: it was due before that."""
    job_id = str(job["id"])
    entry = state["jobs"][job_id]
    if _agent_runner is None:
        report.deferred.append(job_id)
        return False
    _write_doc(state_file(), state)  # like any launch: what changed earlier this tick goes to disk with it
    try:
        _dispatch(job, entry["fire"], now)
    except SchedulerError as exc:
        report.errors.append(f"{job_id}: {exc}")
        return False
    report.started.append(job_id)
    return False


def tick(now: Optional[datetime] = None) -> TickReport:
    """One pass: harvest finished runs, sweep lost ones, launch what is due.

    Synchronous and thread-safe; call it from any thread once per tick. Cheap
    when nothing is due (two small JSON reads). Never raises for a job's
    sake: per-job problems land in ``report.errors``.
    """
    now = _resolve_now(now)
    if not scheduler_enabled():
        return TickReport(enabled=False)
    report = TickReport()
    with _lock:
        try:
            state = _read_doc(state_file())
        except SchedulerError as exc:
            report.errors.append(str(exc))
            return report
        try:
            report.finished.extend(_harvest(state))
            report.lost.extend(_sweep(state, now))
        except SchedulerError as exc:
            report.errors.append(str(exc))
            return report
        changed = bool(report.finished or report.lost)
        try:
            jobs = _read_doc(scheduler_files.jobs_file())["jobs"]
        except SchedulerError as exc:
            report.errors.append(str(exc))
            jobs = {}
        for job_id in sorted(jobs):
            try:
                if _consider(jobs[job_id], state, now, report):
                    changed = True
                elif job_id in report.started:
                    changed = False  # _consider wrote the file; earlier changes went with it
            except Exception as exc:  # noqa: BLE001 — one bad job must not stop the others
                report.errors.append(f"{job_id}: {exc}")
        if changed:
            _write_doc(state_file(), state)
    return report


# ── Run now ──────────────────────────────────────────────────────────────────

def run_now(job_id: str, *, now: Optional[datetime] = None) -> dict:
    """Start the job immediately (``trigger: manual``). Ignores ``enabled`` —
    a manual run is how an agent tests a job before trusting it — and
    does not touch ``next_run``. Single-flight and the shared concurrency cap
    apply to manual runs too (the cap to commands only: see the module's
    docstring). An agent job's manual fire is this second."""
    now = _resolve_now(now)
    with _lock:
        job = _read_doc(scheduler_files.jobs_file())["jobs"].get(job_id)
        if job is None:
            raise UnknownJobError(job_id)
        state = _harvest_for_read()
        agent = is_agent(job)
        if agent and _agent_runner is None:
            raise AgentJobsUnavailable("agent jobs run on storm, which isn't running in this server yet; try again "
                                       "once it has started")
        if job_id in _running or (agent and (state["jobs"].get(job_id) or {}).get("fire")):
            raise JobRunningError(f"{job_id} already has a run in progress")
        if not agent and _commands_running() >= max_concurrent():
            raise ConcurrencyLimitError(f"command concurrency limit ({max_concurrent()}) reached; try again when a run finishes")
        entry = state["jobs"].setdefault(job_id, _initial_state(job, now))
        entry["running_since"] = stamp(now)
        if agent:
            entry["fire"] = {"at": stamp(now), "trigger": "manual"}
        _write_doc(state_file(), state)
        try:
            if agent:
                _dispatch(job, entry["fire"], now)
            else:
                _launch(job, "manual", now)
        except Exception:
            entry["running_since"] = None
            entry.pop("fire", None)
            _write_doc(state_file(), state)
            raise
        return _view(job, entry)
