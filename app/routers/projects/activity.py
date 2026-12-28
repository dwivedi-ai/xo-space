"""The project-activity routes, one file per subject, in the order they are matched."""

from __future__ import annotations

from fastapi import APIRouter

from app.routers.projects import (
    github_issues as project_github_issues,
    peers as project_peers,
    todos as project_todos,
    usage as project_usage,
)

router = APIRouter()
for _part in (
    project_todos,
    project_github_issues,
    project_peers,
    project_usage,
):
    router.include_router(_part.router)
