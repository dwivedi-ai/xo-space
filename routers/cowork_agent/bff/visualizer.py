"""The project-activity routes, one file per subject, in the order they are matched."""

from __future__ import annotations

from fastapi import APIRouter

from routers.cowork_agent.bff import (
    project_activity,
    project_github_issues,
    project_peers,
    project_timeline,
    project_todos,
    project_usage,
)

router = APIRouter()
for _part in (
    project_todos,
    project_github_issues,
    project_peers,
    project_activity,
    project_usage,
    project_timeline,
):
    router.include_router(_part.router)
