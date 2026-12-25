"""The cross-workspace commit relay: one always-on loop (poll, fetch and publish in a single tick, see
``services/cowork_agent/project_sharing/poller.py``). ``PROJECT_SHARING_ENABLED=false`` is an emergency
brake; with no ``XO_SPACE_ID`` or no XO sign-in the loop parks (zero network calls)
and looks again by itself, so it needs no ``ready`` here.
"""

from __future__ import annotations

from app.workers.worker import Worker


def _run():
    from services.cowork_agent.project_sharing.poller import run_relay_poller
    return run_relay_poller()


WORKER = Worker(
    name="relay poller",
    run=_run,
    failed="Relay failed to start",
    started=lambda: "Relay: background task started",
)
