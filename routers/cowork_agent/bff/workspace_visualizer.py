"""Workspace-scope BFF endpoints over ``<projects root>/.xo/``.

Aggregate-of-all-projects view. Same wire contract as the
project-scope endpoints; the aggregation is "union of all per-project
files" done by the watcher. Per-project ``sessionslist.json`` is the
fallback when a workspace-tier file isn't present yet.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Query

from routers.cowork_agent.bff._visualizer_models import (
    ActivityResponse,
    OpenSession,
    TimelineEvent,
    TimelineResponse,
    Workitem,
    _ForbidExtra,
)
from routers.cowork_agent.bff._visualizer_presenter import (
    bad_query as _bad_query,
    parse_types_param as _parse_types_param,
)
# The workspace rollup borrows five names from the project-tier router rather
# than restating them (workitems-plan §7.3, W9).
from routers.cowork_agent.bff.visualizer import (
    _SELF_ALIASES,
    _DOCUMENT_ERRORS,
    _make_workitem_model,
    _self_github_login,
    _self_identities,
)
from services.cowork_agent import scopes
from services.cowork_agent.visualizer.workitems_store import (
    VALID_STATUSES as _WORKITEM_STATUSES,
)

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


# ── /api/workspace/workitems — the agent-pingable rollup ─────────────────────
# workitems-plan §7.3, task W9. The endpoint an agent polls to answer "what is
# assigned to me", across every project on this machine, in one call.


class WorkspaceWorkitem(Workitem):
    """One rollup row: a workitem plus where it lives."""

    #: The project's **directory name** — the id every other route, and every
    #: path helper, takes.
    project_id: str
    #: The project's durable identity from ``project.json``.
    pid: Optional[str] = None


class SkippedProject(_ForbidExtra):
    """A project the rollup could not read, and why."""

    project_id: str
    pid: Optional[str] = None
    #: The store's own code — ``corrupt_document``, ``unsupported_schema``, or
    #: ``unavailable`` for anything else (a directory that went away between
    #: the walk and the read, a permission change).
    code: str
    #: Path-free. The store's message names an absolute path, which is logged
    #: for the operator instead of being served to the caller.
    message: str


class WorkspaceWorkitemsResponse(_ForbidExtra):
    """``GET /api/workspace/workitems`` — the cross-project answer."""

    workitems: list[WorkspaceWorkitem]
    #: Rows in ``workitems`` — after ``?limit=``.
    count: int
    #: Rows that matched — before ``?limit=``. ``total > count`` is the only
    #: way a caller can tell it is seeing part of the answer.
    total: int
    truncated: bool
    #: The ``?assignee=`` value as it arrived, echoed verbatim so a caller can
    #: see what was interpreted. ``null`` when none was given.
    assignee: Optional[str] = None
    #: What that value resolved to, and what rows were actually matched against
    #: (case-insensitively).
    identities: list[str] = []
    #: Why ``me`` could not be resolved in full — currently only
    #: ``no_github_credential``. ``null`` when it resolved, and when no
    #: assignee filter was given.
    assignee_unresolved: Optional[str] = None
    #: How many projects were walked (read *and* skipped).
    projects: int
    skipped: list[SkippedProject] = []


#: What a caller may write for "me".
_ME = _SELF_ALIASES

#: The message served for a skipped project whose failure has no entry in the
#: document-error table — a directory that disappeared between the walk and the
#: read, a permission change, an unreadable pid.
_SKIPPED_FALLBACK = (
    "{document} could not be read for this project, so its workitems are "
    "missing from this answer. The rest of the workspace is unaffected."
)


async def _resolve_assignee(
    raw: Optional[str],
) -> tuple[Optional[list[str]], Optional[str]]:
    """``?assignee=`` → (identities to match, unresolved reason)."""
    value = (raw or "").strip()
    if not value:
        return None, None
    if value.casefold() in _ME:
        # The local half first: it is captured from the environment, needs no
        # network, and must keep working with GitHub switched off.
        identities = list(_self_identities())
        login = await _self_login_or_none()
        if not login:
            return identities, "no_github_credential"
        if login not in identities:
            identities.append(login)
        return identities, None
    login = value[1:].strip() if value.startswith("@") else value
    if not login:
        raise _bad_query("assignee must be `me`, `@login`, or a login")
    return [login], None


async def _self_login_or_none() -> Optional[str]:
    """``_self_github_login`` made total. Never raises, never 500s a poll."""
    try:
        return await _self_github_login()
    except Exception:
        logger.warning(
            "could not resolve this Space's GitHub login; `me` will match "
            "local identities only", exc_info=True,
        )
        return None


def _row_sort_key(row: dict) -> tuple[str, str, str]:
    """Newest first, deterministically."""
    stamp = row.get("updated_at") or row.get("created_at") or ""
    return (str(stamp), str(row.get("_project_id") or ""), str(row.get("id") or ""))


def _skipped_model(entry: dict) -> SkippedProject:
    """
    One skipped project, with the store's path-naming text logged, not served —
    the same split ``_workitem_error`` makes for a 409.
    """
    code = str(entry.get("code") or "unavailable")
    detail = entry.get("detail")
    project_id = str(entry.get("project_id") or "")
    if detail:
        logger.error(
            "workspace rollup skipped project %s (%s): %s",
            project_id, code, detail,
        )
    template = _DOCUMENT_ERRORS.get(code, _SKIPPED_FALLBACK)
    pid = entry.get("pid")
    return SkippedProject(
        project_id=project_id,
        pid=pid if isinstance(pid, str) and pid else None,
        code=code,
        message=template.format(document="workitems.json"),
    )


@router.get(
    "/api/workspace/workitems",
    response_model=WorkspaceWorkitemsResponse,
)
async def workspace_workitems(
    assignee: Optional[str] = Query(
        default=None,
        description="`me`, `@login`, or a login. Matched case-insensitively.",
    ),
    status: Optional[str] = Query(
        default=None, description="Filter to `open` or `closed`.",
    ),
    limit: int = Query(100, ge=1, le=500),
) -> WorkspaceWorkitemsResponse:
    """Every workitem in the workspace, filtered on the **projected** view."""
    if status is not None and status not in _WORKITEM_STATUSES:
        raise _bad_query(f"status must be one of {sorted(_WORKITEM_STATUSES)}")

    identities, unresolved = await _resolve_assignee(assignee)

    workspace = scopes.resolve_scope("xo-workspace-visualizer")
    # Off the event loop: the fan-out is one walk plus a handful of small
    # blocking reads per project, and this route is ``async`` only because
    # resolving ``me`` is.
    rollup = await asyncio.to_thread(
        workspace.rollup_workitems, assignees=identities, status=status,
    )

    rows = sorted(rollup.rows, key=_row_sort_key, reverse=True)
    total = len(rows)
    shown = rows[:limit]
    return WorkspaceWorkitemsResponse(
        workitems=[
            WorkspaceWorkitem(
                **_make_workitem_model(
                    row, in_progress=bool(row.get("_in_progress")),
                ).model_dump(),
                project_id=str(row.get("_project_id") or ""),
                pid=row.get("_pid") if isinstance(row.get("_pid"), str) else None,
            )
            for row in shown
        ],
        count=len(shown),
        total=total,
        truncated=total > len(shown),
        assignee=assignee,
        identities=list(identities or []),
        assignee_unresolved=unresolved,
        projects=rollup.projects,
        skipped=[_skipped_model(entry) for entry in rollup.skipped],
    )
