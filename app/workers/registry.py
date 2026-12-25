"""The table of the background tasks the server starts, and the one that runs them.

``app/lifespan.py`` says where in the start each one starts; :data:`STOP_ORDER`
is the order they are stopped in. To add one: a file in this folder with a
``WORKER``, a line in :data:`WORKERS`, one in :data:`STOP_ORDER` and a step in
the lifespan.
"""

from __future__ import annotations

import asyncio

from app.workers import (
    activity,
    composio_gateway,
    connections,
    issues,
    project_sharing,
    startup_skills,
    storage_upkeep,
    usage,
    usage_report,
    xo_status,
)
from app.workers.worker import Worker
from services import background

WORKERS: dict[str, Worker] = {
    module.WORKER.name: module.WORKER
    for module in (startup_skills, composio_gateway, xo_status, usage, usage_report, issues, connections, activity,
                   storage_upkeep, project_sharing)
}

STOP_ORDER = (
    "usage",
    "usage sync",
    "storage upkeep",
    "watcher",
    "relay poller",
    "startup skills",
    "xo.json status",
    "github poller",
    "connections poller",
    "gateway reconcile",
)


class Workers:
    """The background tasks of one run of the server."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}

    def start(self, name: str) -> None:
        """Start one, unless its switch is off. Never raises: a background task
        that can't start costs its feature, not the server."""
        worker = WORKERS[name]
        try:
            if not worker.enabled():
                if worker.off:
                    print(f"   {worker.off}")
                return
            task = asyncio.create_task(worker.run())
            self._tasks[name] = task
            if worker.on_exit is not None:
                task.add_done_callback(worker.on_exit)
            if worker.registered:
                background.register(name, task, finishes_by_design=worker.finishes_by_design)
            if worker.started is not None:
                print(f"   {worker.started()}")
        except Exception as exc:  # noqa: BLE001 - see the docstring
            print(f"⚠️ {worker.failed} (non-fatal): {exc}")

    async def stop(self) -> None:
        """Cancel each and wait for it, one after the other in :data:`STOP_ORDER`."""
        for name in STOP_ORDER:
            task = self._tasks.pop(name, None)
            if task is None or task.done():
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 - one that ends badly may not keep the others running
                print(f"⚠️ {name} did not stop cleanly: {exc}")
