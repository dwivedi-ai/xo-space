"""Seeds the live status in ``<projects root>/.xo/xo.json`` once. The dispatcher inside
``seed_agent_status()`` picks the right adapter for the Space agent (nothing to do for one without a
status source).
"""

from __future__ import annotations

from app.workers.worker import Worker


def _run():
    from app.agents.shared.xo_manifest import seed_agent_status
    return seed_agent_status()


WORKER = Worker(
    name="xo.json status",
    run=_run,
    failed="xo.json: setup failed",
    started=lambda: "xo.json: status seed scheduled (background)",
    registered=False,
)
