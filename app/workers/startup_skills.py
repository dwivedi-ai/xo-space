"""Installs each local agent's declared boot-time skills: catalog names listed under
``startup_skills`` in ``config/agents/<agent>/settings.json``. Agents that declare none install
nothing. In the background because it shells out to the network (npx/git): the start may not wait on it.
"""

from __future__ import annotations

from app.workers.worker import Worker


def _run():
    from services.cowork_agent.skill_catalog import install_startup_skills
    return install_startup_skills()


WORKER = Worker(
    name="startup skills",
    run=_run,
    failed="Startup skill install failed to schedule",
    started=lambda: "Startup skills: background install scheduled",
    registered=False,
)
