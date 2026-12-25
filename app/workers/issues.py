"""The GitHub issue poller: refreshes the runtime issue mirror for every project with a github.com
remote (docs/workitems-plan.md §6).
"""

from __future__ import annotations

from app.workers.worker import Worker


def _enabled() -> bool:
    from services.cowork_agent.github_poller import poller_enabled
    return poller_enabled()


def _ready() -> bool:
    from services.cowork_agent.github_poller import _remote_ref
    from services.cowork_agent.visualizer.workspace_index import list_project_ids
    return any(_remote_ref(project) is not None for project in list_project_ids())


def _run():
    from services.cowork_agent.github_poller import start_github_poller
    return start_github_poller()


def _started() -> str:
    from services.cowork_agent.github_poller import poll_interval_seconds
    return f"GitHub poller: background task started ({poll_interval_seconds():.0f}s interval)"


WORKER = Worker(
    name="github poller",
    run=_run,
    failed="GitHub poller failed to start",
    started=_started,
    enabled=_enabled,
    ready=_ready,
    waits_until="a project has a GitHub remote",
    look_every_s=30.0,
    off="GitHub poller: disabled by XO_GITHUB_POLL_ENABLED",
)
