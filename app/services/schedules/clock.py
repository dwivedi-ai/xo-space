"""The scheduler's clock: the time now, times as text, and the next time a job is due."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

_STAMP = "%Y-%m-%dT%H:%M:%SZ"


# ── Time ─────────────────────────────────────────────────────────────────────
# Wall-clock, UTC, second granularity — the stamp format the watcher sinks
# write. Durations are the executor's business (it uses the monotonic clock).

def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(_STAMP)


def parse_stamp(text: str) -> datetime:
    return datetime.strptime(text, _STAMP).replace(tzinfo=timezone.utc)


def _resolve_now(now: Optional[datetime]) -> datetime:
    """``now`` is injectable so tests drive the scheduler with fixed times."""
    if now is None:
        return now_utc()
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.replace(microsecond=0)


def advance(next_run: datetime, every_seconds: int, now: datetime) -> datetime:
    """The first slot on this job's grid strictly after ``now``.

    Fixed-rate: slots stay on ``created_at + k * every`` so a slow run does
    not drift the schedule. Missed slots collapse — a machine that was off
    for three days gets one run, not three.
    """
    if next_run > now:
        return next_run
    missed = int((now - next_run).total_seconds() // every_seconds) + 1
    return next_run + timedelta(seconds=every_seconds * missed)
