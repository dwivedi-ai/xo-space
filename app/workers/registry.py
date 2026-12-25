"""The table of the background tasks the server starts, and the one that runs them.

``app/lifespan.py`` says where in the start each one starts; :data:`STOP_ORDER`
is the order they are stopped in. To add one: a file in this folder with a
``WORKER``, a line in :data:`WORKERS`, one in :data:`STOP_ORDER` and a step in
the lifespan.

A task whose feature isn't set up yet (:attr:`Worker.ready`) waits for that
instead of starting, and starts then, without a restart.
"""

from __future__ import annotations

import asyncio
import contextlib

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


def is_ready(worker: Worker) -> bool:
    return worker.ready is None or worker.ready()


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
            if not self._set_up(worker):
                self._tasks[name] = asyncio.create_task(self._start_when_ready(worker))
                print(f"   {name}: waits until {worker.waits_until}")
                return
            task = asyncio.create_task(worker.run())
            self._tasks[name] = task
            self._say_it_runs(worker, task)
        except Exception as exc:  # noqa: BLE001 - see the docstring
            print(f"⚠️ {worker.failed} (non-fatal): {exc}")

    @staticmethod
    def _set_up(worker: Worker) -> bool:
        try:
            return is_ready(worker)
        except Exception as exc:  # noqa: BLE001 - it looks again later
            print(f"⚠️ {worker.name}: can't tell yet whether it is set up: {exc}")
            return False

    @staticmethod
    def _say_it_runs(worker: Worker, task: asyncio.Task) -> None:
        if worker.on_exit is not None:
            task.add_done_callback(worker.on_exit)
        if worker.registered:
            background.register(worker.name, task, finishes_by_design=worker.finishes_by_design)
        if worker.started is not None:
            print(f"   {worker.started()}")

    async def _start_when_ready(self, worker: Worker) -> None:
        """Look until the feature is set up, then be the worker's task. The Doctor
        hears of it only then: a job with nothing to do is not a stopped one."""
        ready = False
        while not ready:
            await asyncio.sleep(worker.look_every_s)
            with contextlib.suppress(Exception):      # said once, at the start
                ready = is_ready(worker)
        self._say_it_runs(worker, asyncio.current_task())
        await worker.run()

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
