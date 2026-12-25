"""What happened in a project, newest first (``/api/xo-projects/{id}/timeline``)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Query

from app.schemas.projects.activity import TimelineEvent, TimelineResponse
from routers.cowork_agent.bff._visualizer_errors import _require_project
from routers.cowork_agent.bff._visualizer_presenter import (
    bad_query as _bad_query,
    parse_types_param as _parse_types_param,
)

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get(
    "/api/xo-projects/{project_id}/timeline",
    response_model=TimelineResponse,
    response_model_exclude_unset=True,
)
def project_timeline(
    project_id: str,
    limit: int = Query(100, ge=1, le=500),
    before: Optional[str] = Query(None),
    types: Optional[str] = Query(None),
) -> TimelineResponse:
    """Newest-first event stream for one project."""
    if before is not None:
        try:
            datetime.fromisoformat(before.replace("Z", "+00:00"))
        except ValueError as exc:
            raise _bad_query("before must be an ISO-8601 timestamp") from exc

    type_set = _parse_types_param(types)
    scope = _require_project(project_id)
    events = scope.read_timeline(limit=limit, before=before, types=type_set)

    out: list[TimelineEvent] = []
    for ev in events:
        try:
            out.append(TimelineEvent(**ev))
        except Exception:
            logger.warning("timeline: dropping an event that failed validation")
            continue

    next_cursor = out[-1].ts if len(out) == limit else None
    return TimelineResponse(project_id=project_id, events=out, next_cursor=next_cursor)
