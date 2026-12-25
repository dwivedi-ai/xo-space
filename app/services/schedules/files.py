"""Where the saved jobs, their state and their runs are kept, and how they are read and written."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

from app.core.environment import logs_dir, scheduler_dir
from app.utils.safe_read import read_text_guarded

SCHEMA = 1


class SchedulerError(Exception):
    """A scheduler file cannot be read, or an operation is not valid now."""


class UnknownJobError(SchedulerError):
    """No job with that id."""


class JobRunningError(SchedulerError):
    """The job already has a run in progress (single-flight)."""


class ConcurrencyLimitError(SchedulerError):
    """All command execution slots are occupied."""


class AgentJobsUnavailable(SchedulerError):
    """No agent runner is registered: storm isn't running in this server."""


# ── Paths ────────────────────────────────────────────────────────────────────

def jobs_file() -> Path:
    return scheduler_dir() / "jobs.json"


def state_file() -> Path:
    return scheduler_dir() / "state.json"


def runs_file(job_id: str) -> Path:
    return scheduler_dir() / "runs" / f"{job_id}.jsonl"


def log_file(job_id: str) -> Path:
    # Logs are safe to delete, so they sit with the other logs, not the history.
    return logs_dir() / "scheduler" / f"{job_id}.log"


# ── Documents ────────────────────────────────────────────────────────────────

def _empty_doc() -> dict:
    return {"schema": SCHEMA, "jobs": {}}


def _read_doc(path: Path) -> dict:
    """Absent → empty document. Corrupt → SchedulerError; never rewritten."""
    try:
        text = read_text_guarded(path)
    except FileNotFoundError:
        return _empty_doc()
    except OSError as exc:
        raise SchedulerError(f"{path} is not readable: {exc}") from exc
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SchedulerError(
            f"{path} is not valid JSON ({exc}); repair or delete it — the scheduler "
            f"will not rewrite a file it cannot read"
        ) from exc
    if shape_problem(doc) is not None:
        raise SchedulerError(f"{path} must be a JSON object with a 'jobs' object")
    return doc


def shape_problem(doc: Any) -> Optional[str]:
    """Why ``jobs.json`` or ``state.json`` is refused, or ``None``. Pure, so
    xo-doctor can ask the scheduler's own question."""
    if not isinstance(doc, dict):
        return f"the document is a {type(doc).__name__}, expected object"
    jobs = doc.get("jobs")
    if jobs is None:
        return "no jobs object"
    if not isinstance(jobs, dict):
        return f"jobs is a {type(jobs).__name__}, expected object"
    return None


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # Windows, or a filesystem without modes


def _write_doc(path: Path, doc: dict) -> None:
    """Atomic replace. Deliberately not the visualizer's ``write_json_atomic``:
    the scheduler must not depend on the watcher's package — the dependency
    points the other way (the watcher calls us)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _chmod_private(tmp)
        os.replace(tmp, path)
    except OSError as exc:
        raise SchedulerError(f"{path} could not be written: {exc}") from exc


#: The ``type`` of every line in ``runs/<id>.jsonl``; ``status`` is the outcome.
RUN_EVENT_TYPE = "job.run"


def _run_line(job_id: str, record: dict) -> dict:
    """One history line: ``ts`` (when the run ended) and ``type`` first, like
    every other event log, then the job id and the run record itself."""
    head = {"ts": record.get("finished_at"), "type": RUN_EVENT_TYPE, "job_id": job_id}
    return {**head, **{k: v for k, v in record.items() if k not in head}}


def _append_run(job_id: str, record: dict) -> None:
    path = runs_file(job_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(_run_line(job_id, record), ensure_ascii=False) + "\n")
        _chmod_private(path)
    except OSError as exc:
        raise SchedulerError(f"{path} could not be appended: {exc}") from exc
