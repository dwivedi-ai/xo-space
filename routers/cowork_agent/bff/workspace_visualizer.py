"""Workspace-scope BFF endpoints over ``<projects root>/.xo/``.

Aggregate-of-all-projects view. Same wire contract as the
project-scope endpoints; the aggregation is "union of all per-project
files" done by the watcher. Per-project ``sessionslist.json`` is the
fallback when a workspace-tier file isn't present yet.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Query

from routers.cowork_agent.bff._visualizer_models import (
    ActivityResponse,
    OpenSession,
    TimelineEvent,
    TimelineResponse,
)
from routers.cowork_agent.bff._visualizer_presenter import (
    bad_query as _bad_query,
    parse_types_param as _parse_types_param,
)
from services.cowork_agent import scopes

logger = logging.getLogger(__name__)

router = APIRouter()


# ── /api/xo-projects/activity ────────────────────────────────────────────────


@router.get(
    "/api/xo-projects/activity",
    response_model=ActivityResponse,
)
def workspace_activity() -> ActivityResponse:
    """Workspace-wide live presence — union of every project's open sessions.

    Empty when no project has live presence yet. Each open-session
    row carries ``project_id`` so the UI can group by project.
    """
    workspace = scopes.resolve_scope("xo-workspace-visualizer")
    raw = workspace.read_activity() or {}
    open_sessions: list[OpenSession] = []
    for s in raw.get("open_sessions") or []:
        if not isinstance(s, dict):
            continue
        try:
            open_sessions.append(
                OpenSession(
                    session_id=str(s["session_id"]),
                    runtime=s.get("runtime"),
                    agent=str(s["agent"]),
                    user_id=str(s["user_id"]),
                    opened_at=str(s["opened_at"]),
                    last_activity_at=str(s["last_activity_at"]),
                    host=s.get("host"),
                    project_id=s.get("project_id"),
                )
            )
        except (KeyError, ValueError):
            continue
    return ActivityResponse(
        project_id=None,
        updated_at=raw.get("updated_at"),
        open_sessions=open_sessions,
    )


# ── /api/xo-projects/timeline ────────────────────────────────────────────────


@router.get(
    "/api/xo-projects/timeline",
    response_model=TimelineResponse,
    response_model_exclude_unset=True,
)
def workspace_timeline(
    limit: int = Query(100, ge=1, le=500),
    before: Optional[str] = Query(None),
    types: Optional[str] = Query(None),
) -> TimelineResponse:
    """Multiplexed workspace timeline. Each event tagged with ``project_id``.

    Reads ``~/.quirq/projects/timeline.jsonl``: history in the state root,
    beside the per-project timelines. Empty if the watcher has not materialised it yet.
    """
    if before is not None:
        try:
            datetime.fromisoformat(before.replace("Z", "+00:00"))
        except ValueError as exc:
            raise _bad_query("before must be an ISO-8601 timestamp") from exc

    type_set = _parse_types_param(types)
    workspace = scopes.resolve_scope("xo-workspace-visualizer")
    events = workspace.read_timeline(limit=limit, before=before, types=type_set)

    out: list[TimelineEvent] = []
    for ev in events:
        try:
            out.append(TimelineEvent(**ev))
        except Exception:
            logger.warning("timeline: dropping an event that failed validation")
            continue

    next_cursor = out[-1].ts if len(out) == limit else None
    return TimelineResponse(project_id=None, events=out, next_cursor=next_cursor)
