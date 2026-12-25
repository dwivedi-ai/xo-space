"""Environment-derived runtime facts that are needed below the services layer.

Two things both ``services/`` and ``app/utils/`` have to agree on, defined once:

- ``quirq_state_dir()`` — the machine-local Quirq state root, defined in
  ``app/core/paths/__init__.py``. Re-exported by
  ``app.core.storage.paths`` (the documented entry point for
  service code); ``app/services/schedules/commands.py`` imports it from here because
  ``app/utils/`` must not import ``services/``.
- ``watcher_tick_interval_seconds()`` — how often the visualizer watcher
  ticks. The watcher uses it to sleep; the command scheduler uses it as the
  only lower bound on a job's interval (it is called once per tick, so a
  shorter interval could not be honoured).

No other module reads ``QUIRQ_WATCHER_INTERVAL_SECONDS``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from app.core.paths import ENV_STATE_ROOT, quirq_state_dir  # noqa: F401  (both re-exported)

ENV_WATCHER_INTERVAL = "QUIRQ_WATCHER_INTERVAL_SECONDS"


def logs_dir() -> Path:
    """``<state root>/logs/``: every saved command's output.
    Defined here, below the services layer, because ``app/core/commands`` writes
    there; ``app.core.storage.layout`` re-exports it."""
    return quirq_state_dir() / "logs"


def inbox_activity_dir() -> Path:
    """``<state root>/inbox/activity/``: the command log and its archive, stored
    under the Space UI page they belong to (Inbox → Activity). Defined here for
    the same reason as :func:`logs_dir`."""
    return quirq_state_dir() / "inbox" / "activity"


def scheduler_dir() -> Path:
    """``<state root>/scheduler/``: saved commands, their state and run history.
    Defined here because ``app/services/schedules/commands.py`` may not import
    services; ``app.core.storage.layout`` re-exports it."""
    return quirq_state_dir() / "scheduler"


def watcher_tick_interval_seconds() -> float:
    """Seconds between watcher ticks: ``$QUIRQ_WATCHER_INTERVAL_SECONDS``,
    default 1, clamped to 0.25–60 (below that the tick would spin; above it the
    liveness view would show the watcher as dead between ticks)."""
    raw = (os.getenv(ENV_WATCHER_INTERVAL, "1") or "1").strip()
    try:
        interval = float(raw)
    except ValueError:
        interval = 1.0
    return min(60.0, max(0.25, interval))


def env_flag(name: str, default: bool) -> bool:
    """An on/off setting: ``1``, ``true``, ``yes`` or ``on`` is on, unset the default."""
    raw = (os.getenv(name, "") or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def env_number(name: str, default: float, *, minimum: float, log: logging.Logger) -> float:
    """A number setting, at least ``minimum``; one that isn't a number is said in ``log``."""
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        log.warning("%s=%r is not a number; using %s", name, raw, default)
        return default
