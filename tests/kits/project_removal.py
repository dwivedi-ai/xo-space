"""What project removal's checks say about a project, without removing it."""

from __future__ import annotations

from app.services.projects import management


async def removal_status(project_id: str) -> dict:
    """The checks ``remove_project`` makes first, on the project as it is."""
    with management._opened(project_id) as (_, path, _, project_fd):
        return await management._inspect(project_id, path, project_fd)
