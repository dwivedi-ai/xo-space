"""``GET /`` and ``GET /health``: is the server up, which version, how is it set up."""

from __future__ import annotations

import datetime

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from app.core.cli_paths import CLAUDE_CLI_PATH, CODEX_CLI_PATH
from app.core.config import STAGE
from app.core.version import VERSION
from routers.auth.auth import get_auth_state
from services.swarm_api import base_url as swarm_base_url

router = APIRouter()


@router.get("/")
async def root(request: Request):
    """Root endpoint.

    Browsers (``Accept: text/html``) are redirected to the Space UI at
    ``/space/``; API clients and health checks still receive the JSON status.
    This lets the workspace root URL land on the UI when the API is proxied at
    the port root (e.g. a Coder subdomain app whose base is the port itself,
    not ``/space``); the UI then talks to the API same-origin.
    """
    if "text/html" in request.headers.get("accept", ""):
        # Carry the query string across the redirect (still percent-encoded),
        # so links like /?project=x land on /space/?project=x.
        query = request.url.query
        url = f"/space/?{query}" if query else "/space/"
        return RedirectResponse(url=url, status_code=307)
    return {"status": "XO Space API running"}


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
        "claude_cli": CLAUDE_CLI_PATH,
        "codex_cli": CODEX_CLI_PATH,
    }
