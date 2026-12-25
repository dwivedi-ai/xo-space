"""Builds the app: the middleware every request passes, then the endpoints. ``run()`` serves it.

``server.py`` at the top of the checkout is what the hosted image, CI and the
scripts start; it takes everything from here. What runs behind the endpoints
is started and stopped by ``app/lifespan.py``.
"""

from __future__ import annotations

import os

# First: importing it loads the environment, and modules below read variables at import.
from app.core.config import CORS_ORIGINS, STAGE, reload_on_change

import uvicorn
from fastapi import FastAPI

from app.core.paths import REPO_ROOT
from app.core.version import VERSION
from app.lifespan import lifespan
from app.middleware import add_middleware
from app.routers.agents.gateway import router as gateway_router
from app.routers.ai_auth_debug import router as ai_auth_debug_router
from app.routers.app_process import router as app_process_router
from app.routers.health import router as health_router
from routers.advisory import router as advisory_router
from routers.auth.auth import router as auth_router
from routers.cowork_agent import all_routers as cowork_agent_routers
from routers.schedules import router as schedules_router
from routers.space import mount_space, router as space_router
from routers.status.channels import router as channels_router
from routers.status.models import router as models_router
from routers.status.providers import router as providers_router
from routers.telemetry_sources import router as telemetry_sources_router
from routers.xo_data import router as xo_data_router
from utils.local_port import LocalPortsUnavailableError, resolve_server_port


def create_app() -> FastAPI:
    app = FastAPI(
        title="XO Space API",
        description="XO Space API - local control plane brokering chat to coding-agent runtimes",
        version=VERSION,
        lifespan=lifespan,
    )
    add_middleware(app, CORS_ORIGINS)

    # The order is part of the API: of two routes that match, the first answers.
    app.include_router(auth_router)
    app.include_router(models_router)
    app.include_router(channels_router)
    app.include_router(providers_router)
    # What serves the xo-cowork frontend, with the active agent's own routes.
    for router in cowork_agent_routers:
        app.include_router(router)
    # The command scheduler's API (jobs run by the watcher tick).
    app.include_router(schedules_router)
    # Telemetry source configuration (the Agents tab's Configure page).
    app.include_router(telemetry_sources_router)
    # The space advisory's live facts (usage, paid usage, machine, sessions).
    app.include_router(advisory_router)
    # The Space UI: static files, its server control and the workspace data it reads.
    app.include_router(space_router)
    app.include_router(xo_data_router)
    mount_space(app)

    app.include_router(health_router)
    app.include_router(ai_auth_debug_router)
    app.include_router(gateway_router)
    app.include_router(app_process_router)
    return app


app = create_app()


def run() -> None:
    """Serve ``server:app`` until stopped."""
    # Loopback unless HOST says otherwise: the API has no login, so listening on
    # every interface would expose the user's files to the whole network. The
    # Docker image sets HOST=0.0.0.0 inside the container instead.
    host = os.getenv("HOST", "127.0.0.1")
    requested_port = int(os.getenv("PORT", "5002"))
    try:
        port = resolve_server_port(
            host=host,
            requested_port=requested_port,
            stage=STAGE,
        )
    except LocalPortsUnavailableError as exc:
        print(f"❌ {exc}")
        raise SystemExit(1) from exc

    if port != requested_port:
        print(
            f"⚠️ Local port {requested_port} is already in use; "
            f"using http://{host}:{port} instead."
        )
        os.environ["PORT"] = str(port)

    # proxy_headers=False: the app applies X-Forwarded-* itself, after
    # recording the TCP peer (routers/browser_guard.add_forwarding_middleware).
    if reload_on_change():
        uvicorn.run(
            "server:app",
            host=host,
            port=port,
            reload=True,
            reload_dirs=[str(REPO_ROOT)],
            proxy_headers=False,
        )
    else:
        uvicorn.run("server:app", host=host, port=port, reload=False, proxy_headers=False)
