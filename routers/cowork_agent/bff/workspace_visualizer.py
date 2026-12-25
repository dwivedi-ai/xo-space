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
    SessionCostSummary,
    SessionListResponse,
    TimelineEvent,
    TimelineResponse,
    UsageAnalyticsResponse,
    UsageSummaryCardResponse,
)
from routers.cowork_agent.bff import _usage_views
from routers.cowork_agent.bff._visualizer_presenter import (
    bad_query as _bad_query,
    check_dates as _check_dates,
    parse_types_param as _parse_types_param,
)
from services.cowork_agent import scopes
from services.cowork_agent.visualizer.workspace.sessionslist import usage_rows

logger = logging.getLogger(__name__)

router = APIRouter()


# ── Helpers ───────────────────────────────────────────────────────────────────




def _usage_scope() -> _usage_views.Scope:
    """Every project's sessions (from the usage service; see ``_usage_views``)."""
    return _usage_views.Scope(None, usage_rows())


# ── /api/xo-projects/usage — UsageStats-shaped aggregate ─────────────────────
#
# The canonical ``/api/usage`` response shape, over every xo-project's sessions,
# so the xo-coworker dashboard's ``useUsage`` hook can show the workspace picture.

@router.get("/api/xo-projects/usage")
def workspace_usage_dashboard(
    days: int = Query(30, ge=1, le=365),
) -> dict:
    """Workspace-aggregated ``UsageStats`` (UI-facing shape)."""
    return _usage_views.dashboard(_usage_scope(), days)


# ── /api/xo-projects/usage/summary/card ──────────────────────────────────────


@router.get(
    "/api/xo-projects/usage/summary/card",
    response_model=UsageSummaryCardResponse,
)
def workspace_usage_summary_card(
    days: int = Query(5, ge=1, le=365),
) -> UsageSummaryCardResponse:
    """Workspace-wide usage card (all projects combined)."""
    return _usage_views.summary_card(_usage_scope(), days)


# ── /api/xo-projects/usage/analytics ─────────────────────────────────────────


@router.get(
    "/api/xo-projects/usage/analytics",
    response_model=UsageAnalyticsResponse,
)
def workspace_usage_analytics(
    days: Optional[int] = Query(None, ge=1, le=365),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
) -> UsageAnalyticsResponse:
    """Workspace-wide analytics dashboard. Mirrors ``/api/usage/analytics``."""
    _check_dates(start, end)
    return _usage_views.analytics(_usage_scope(), days, start, end)


# ── /api/xo-projects/usage/sessions ──────────────────────────────────────────


@router.get(
    "/api/xo-projects/usage/sessions",
    response_model=SessionListResponse,
)
def workspace_usage_sessions() -> SessionListResponse:
    """Workspace-wide session list: one row per session across all projects, each
    tagged with ``projectId``."""
    return _usage_views.sessions(_usage_scope(), with_project=True)


# ── /api/xo-projects/usage/summary ───────────────────────────────────────────


@router.get(
    "/api/xo-projects/usage/summary",
    response_model=SessionCostSummary,
)
def workspace_usage_summary(
    days: Optional[int] = Query(None, ge=1, le=365),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
) -> SessionCostSummary:
    """Workspace-wide aggregate ``SessionCostSummary``. ``sessionId`` is the sentinel
    ``"all-projects"``; ``sessions[]`` lists every session across every project."""
    _check_dates(start, end)
    return _usage_views.summary(_usage_scope(), days, start, end)


# ── /api/xo-projects/usage/sessions/{session_id} ─────────────────────────────


@router.get(
    "/api/xo-projects/usage/sessions/{session_id}",
    response_model=SessionCostSummary,
)
def workspace_usage_one_session(session_id: str) -> SessionCostSummary:
    """Single-session detail across the whole workspace, by composite key or the
    runtime's own session id."""
    rows = usage_rows()
    row = rows.get(session_id) or next((r for r in rows.values() if r.get("nativeSessionId") == session_id), None)
    native = (row.get("nativeSessionId") or session_id) if row else session_id
    return _usage_views.one_session(_usage_views.Scope(None, rows), native)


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
