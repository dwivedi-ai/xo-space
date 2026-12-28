"""Router aggregation: every route file the app mounts.

Each route module exposes a single `router: APIRouter`. `all_routers` is the
ordered list `app/main.py` uses to mount them onto the FastAPI app.

Migrated from bridge/routes/__init__.py on 2026-04-20. Bridge's health route
is intentionally not migrated (xo-space's existing /health stays).
"""

from fastapi import APIRouter

from app.agents.shared.loader import try_load_capability
from app.agents.shared.lifecycle import legacy as runtime_lifecycle_legacy

from app.routers.agents.profiles import router as agents_router
from app.routers.agents.channels import router as channels_router
from app.routers.chat.plain import router as chat_router
from app.routers.agents.config import router as config_router
from app.routers.integrations.composio import router as composio_router
from app.routers.projects.home_files import router as files_router
from app.routers.integrations.gdrive import router as gdrive_router
from app.routers.integrations.github_cli import router as github_cli_router
from app.routers.integrations.github_pat import router as github_pat_router
from app.routers.integrations.magicpath import router as magicpath_router
from app.routers.integrations.composio_mcp_proxy import router as mcp_proxy_router
from app.routers.agents.remote_control import router as remote_control_router
from .doctor import router as doctor_router
from app.routers.settings import router as runtime_config_router
from app.routers.agents.lifecycle import router as runtime_lifecycle_router
from app.routers.agents.model_servers import router as runtime_model_servers_router
from app.routers.integrations.onedrive import router as onedrive_router
from app.routers.secrets_env import router as secrets_router
from app.routers.chat.sessions_history import router as sessions_router
from .skills import router as skills_router
from .terminal import router as terminal_router
from .usage import router as usage_router
from app.routers.integrations.vercel import router as vercel_router
from .opentelemetry import router as opentelemetry_router
from app.routers.projects.backup import router as xo_projects_sync_router
from app.routers.chat import personas_router, storm_routers
from app.routers.integrations.polling import router as connections_router
from app.routers.launchpad import router as deploy_router
from app.routers.inbox import router as inbox_router
from app.routers.projects.clones import router as project_clones_router
from app.routers.projects.sharing import router as project_sharing_router
from app.routers.projects.management import router as project_management_router
from app.routers.secrets import router as bff_secrets_router
from app.routers.projects.activity import router as project_activity_router
from app.routers.projects.space_activity import router as space_activity_router
from app.routers.projects.files import router as xo_project_files_router
from app.routers.projects.browse import router as xo_projects_router
from app.routers.projects.finder import router as coworker_finder_router
from app.routers.projects.github_items import router as coworker_github_router
from app.routers.updates import router as coworker_updates_router
from app.routers.projects.at_commit import router as coworker_versions_router


def _active_agent_routes() -> list[APIRouter]:
    """Mount the Space agent's own ``routes.py`` at boot; only an exception ships one, runtimes are served per call."""
    mod = try_load_capability("routes")
    router = getattr(mod, "router", None) if mod else None
    return [router] if router is not None else []


all_routers: list[APIRouter] = [
    sessions_router,
    opentelemetry_router,
    chat_router,
    *storm_routers,
    personas_router,
    agents_router,
    config_router,
    channels_router,
    *_active_agent_routes(),
    runtime_lifecycle_router,
    runtime_model_servers_router,
    # every runtime's old Connect URLs, from its manifest, on every Space
    runtime_lifecycle_legacy.router(),
    remote_control_router,
    files_router,
    secrets_router,
    usage_router,
    skills_router,
    doctor_router,
    runtime_config_router,
    gdrive_router,
    onedrive_router,
    github_pat_router,
    github_cli_router,
    # magicpath before vercel: its GET /callback dispatcher must match first;
    # it delegates vercel-shaped requests to vercel_oauth_callback unchanged.
    magicpath_router,
    vercel_router,
    composio_router,
    mcp_proxy_router,
    xo_projects_router,
    xo_project_files_router,
    project_management_router,
    project_sharing_router,
    inbox_router,
    connections_router,
    deploy_router,
    bff_secrets_router,
    project_activity_router,
    space_activity_router,
    project_clones_router,
    coworker_versions_router,
    coworker_finder_router,
    coworker_github_router,
    coworker_updates_router,
    xo_projects_sync_router,
    terminal_router,
]
