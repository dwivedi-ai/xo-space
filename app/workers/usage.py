"""The usage service: keeps ``telemetry.db`` current from every runtime's own files. Requests share
the initial ingestion and read the published store.
"""

from __future__ import annotations

from app.workers.worker import Worker


def _run():
    from app.services import usage as telemetry
    return telemetry.run()


WORKER = Worker(
    name="usage",
    run=_run,
    failed="Usage service failed to start",
    started=lambda: "Usage service: background task started",
)
