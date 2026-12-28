"""Keeps XO's own logs in shape, silently (``app/services/doctor``): not registered, so never a Doctor card.
"""

from __future__ import annotations

from app.workers.worker import Worker


def _run():
    from app.services.doctor import log_upkeep as job
    return job.run()


WORKER = Worker(
    name="storage upkeep",
    run=_run,
    failed="Storage upkeep failed to start",
    registered=False,
)
