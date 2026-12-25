"""Points every agent that supports it at this workspace's Composio MCP proxy, and keeps it that way:
one sweep, retries with backoff while XO is unreachable, then a periodic reconcile
(``COMPOSIO_MCP_RECONCILE_INTERVAL``). This is the only install path; there is no manual endpoint. In the
background because resolving the workspace-scoped principal costs one XO round trip. Installs nothing when
the backend holds no XO credential or has no workspace identity.
"""

from __future__ import annotations

from app.workers.worker import Worker


def _ready() -> bool:
    from services.cowork_agent.connectors.composio import byo_key, service
    return byo_key.configured() and bool(service.gateway_install_agents())


def _run():
    from services.cowork_agent.connectors.composio.service import gateway_reconcile_loop
    return gateway_reconcile_loop()


WORKER = Worker(
    name="gateway reconcile",
    run=_run,
    failed="Composio MCP gateway install failed to schedule",
    started=lambda: "Composio MCP: background gateway install + reconcile scheduled",
    finishes_by_design=True,
    ready=_ready,
    waits_until="a Composio API key is saved",
)
