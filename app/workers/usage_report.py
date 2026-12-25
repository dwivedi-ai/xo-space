"""The daily usage sync: reports the finished days to XO.
"""

from __future__ import annotations

from app.workers.worker import Worker


def _ready() -> bool:
    from app.core.identity.sign_in import get_auth_token
    return bool(get_auth_token())


def _run():
    from app.services.usage.daily_report import start_usage_sync_scheduler
    return start_usage_sync_scheduler()


WORKER = Worker(
    name="usage sync",
    run=_run,
    failed="Usage sync failed to start",
    started=lambda: "Usage sync: background task started",
    ready=_ready,
    waits_until="Space is signed in to XO",
)
