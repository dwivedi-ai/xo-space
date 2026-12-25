"""The daily usage sync: reports the finished days to XO.
"""

from __future__ import annotations

from app.workers.worker import Worker


def _run():
    from services.usage_sync import start_usage_sync_scheduler
    return start_usage_sync_scheduler()


WORKER = Worker(
    name="usage sync",
    run=_run,
    failed="Usage sync failed to start",
    started=lambda: "Usage sync: background task started",
)
