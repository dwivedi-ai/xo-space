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
from app.routers.health import router as health_router
from app.routers import ui
from app.routers.limits import router as advisory_router
from app.routers.auth import router as auth_router
from app.routers.mount import all_routers as cowork_agent_routers
from app.routers.chat.schedules import router as schedules_router
from app.routers.space import router as space_router
from app.routers.agents.channels_status import router as channels_router
from app.routers.agents.models_status import router as models_router
from app.routers.agents.providers_status import router as providers_router
from app.routers.telemetry_sources import router as telemetry_sources_router
from app.routers.space_files import router as xo_data_router
from app.core.local_port import LocalPortsUnavailableError, resolve_server_port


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
    # Server control and set-up status, and the session telemetry file.
    app.include_router(space_router)
    app.include_router(xo_data_router)

    app.include_router(health_router)
    app.include_router(gateway_router)
    # The pages at "/": last, so no file of the UI can hide a route above.
    ui.add_ui(app)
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
    # recording the TCP peer (app/middleware/browser_guard.add_forwarding_middleware).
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
