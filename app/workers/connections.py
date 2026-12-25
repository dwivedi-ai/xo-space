"""The connections poller: runs each due connection's collectors over the Composio MCP upstream and
appends to ``~/.quirq/connections/<toolkit>/events.jsonl``, which the Inbox's connections feeder reads.
"""

from __future__ import annotations

from app.workers.worker import Worker


def _enabled() -> bool:
    from services.connections.poller import poller_enabled
    return poller_enabled()


def _ready() -> bool:
    from services.connections.store import list_configured
    return bool(list_configured())


def _run():
    from services.connections.poller import start_connections_poller
    return start_connections_poller()


def _started() -> str:
    from services.connections.poller import tick_seconds
    return f"Connections poller: background task started ({tick_seconds():.0f}s tick)"


WORKER = Worker(
    name="connections poller",
    run=_run,
    failed="Connections poller failed to start",
    started=_started,
    enabled=_enabled,
    ready=_ready,
    waits_until="a connection is set up",
    off="Connections poller: disabled by XO_CONNECTIONS_POLL_ENABLED",
)
