"""The visualizer watcher: materialises portable project metadata from the active runtime's native
session store. Without it the endpoints keep serving whatever is already on disk.
"""

from __future__ import annotations

import asyncio
import logging
import os

from app.workers.worker import Worker


_logger = logging.getLogger("xo_space.lifespan")


def _report_watcher_task_exit(task: "asyncio.Task") -> None:
    """Surface a watcher task that died, instead of losing it to the GC."""
    try:
        if task.cancelled():
            return
        error = task.exception()
    except asyncio.CancelledError:
        return
    except Exception:  # pragma: no cover - defensive; a callback may not raise
        return
    try:
        if error is None:
            _logger.warning(
                "Watcher task exited on its own; no further ticks will run"
            )
        else:
            _logger.error(
                "Watcher task died (non-fatal): %r", error, exc_info=error
            )
    except Exception:  # pragma: no cover - logging must not break shutdown
        pass


def _enabled() -> bool:
    return os.getenv("QUIRQ_WATCHER_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}


def _run():
    from services.cowork_agent.visualizer.watcher import start_watcher
    return start_watcher()


WORKER = Worker(
    name="watcher",
    run=_run,
    failed="Watcher failed to start",
    started=lambda: "Watcher: background task started",
    enabled=_enabled,
    off="Watcher: disabled by runtime configuration",
    on_exit=_report_watcher_task_exit,
)
