"""``GET /health``: is the server up, which version, how is it set up."""

from __future__ import annotations

import datetime

from fastapi import APIRouter

from app.core.config import IS_LOCAL_STAGE, STAGE
from app.core.version import VERSION
from app.core.identity.sign_in import get_auth_state
from app.agents.shared.registry.manifests import health_clis
from app.integrations.swarm_api import base_url as swarm_base_url

router = APIRouter()

#: The command of each agent that /health names, from the agents' manifests.
AGENT_CLIS = health_clis(local=IS_LOCAL_STAGE)


@router.get("/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "version": VERSION,
        "timestamp": datetime.datetime.now().isoformat(),
        "chat_api_url": swarm_base_url(),
        "stage": STAGE,
        "auth": get_auth_state(),
        **AGENT_CLIS,
    }
