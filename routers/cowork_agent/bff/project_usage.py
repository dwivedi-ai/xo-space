"""What a project's sessions used (``/api/xo-projects/{id}/usage/summary``)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Query

from app.schemas.projects.activity import SessionCostSummary
from routers.cowork_agent.bff import _usage_views
from routers.cowork_agent.bff._visualizer_errors import _require_project
from routers.cowork_agent.bff._visualizer_presenter import check_dates as _check_dates
from services.cowork_agent.visualizer.workspace.sessionslist import usage_rows

router = APIRouter()


def _usage_scope(project_id: str) -> _usage_views.Scope:
    _require_project(project_id)
    return _usage_views.Scope(project_id, usage_rows(project_id))


@router.get(
    "/api/xo-projects/{project_id}/usage/summary",
    response_model=SessionCostSummary,
)
def project_usage_summary(
    project_id: str,
    days: Optional[int] = Query(None, ge=1, le=365),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
) -> SessionCostSummary:
    """Aggregate ``SessionCostSummary`` across this project's sessions, plus a
    ``sessions[]`` array with per-session sub-summaries. Mirrors ``/api/usage/summary``."""
    _check_dates(start, end)
    return _usage_views.summary(_usage_scope(project_id), days, start, end)
