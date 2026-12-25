"""Project-scope BFF endpoints over one project's state."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

logger = logging.getLogger(__name__)

from routers.cowork_agent.bff._visualizer_models import (
    ActivityResponse,
    CreateTodoRequest,
    DeleteTodoResponse,
    GithubIssue,
    GithubIssueAssignee,
    GithubIssuesResponse,
    GithubMirrorError,
    CreatePeerRequest,
    DeletePeerResponse,
    OpenSession,
    Peer,
    PeersResponse,
    SessionCostSummary,
    SessionListResponse,
    SessionTodos,
    TimelineEvent,
    TimelineResponse,
    Todo,
    TodosResponse,
    UpdatePeerRequest,
    UpdateTodoRequest,
    UsageAnalyticsResponse,
    UsageSummaryCardResponse,
)
from routers.cowork_agent.bff import _usage_views
from routers.cowork_agent.bff._visualizer_presenter import (
    bad_query as _bad_query,
    check_dates as _check_dates,
    parse_types_param as _parse_types_param,
)
from services.cowork_agent import github_poller, scopes
from services.cowork_agent.visualizer.peers_store import VALID_ROLES as _PEER_ROLES
from services.cowork_agent.visualizer.todo_status import VALID_TODO_STATUSES
from services.cowork_agent.visualizer.workspace.sessionslist import usage_rows
from services.cowork_agent.visualizer.workitem_projection import (
    ISSUE_STATE_REASONS as _ISSUE_STATE_REASONS,
    ISSUE_STATES as _ISSUE_STATES,
    mirror_issues,
)

router = APIRouter()


# ── Common helpers ────────────────────────────────────────────────────────────


def _require_project(project_id: str) -> scopes.VisualizerScope:
    """Resolve a project-scope visualizer handle or 404."""
    scope = scopes.resolve_scope("xo-projects-visualizer", project_id)
    if not scope.project_exists():
        raise HTTPException(
            status_code=404,
            detail={"code": "project_not_found", "message": "Project not found."},
        )
    return scope


# ── /api/xo-projects/{id}/usage/* (from the usage service: _usage_views) ──────


def _usage_scope(project_id: str) -> _usage_views.Scope:
    _require_project(project_id)
    return _usage_views.Scope(project_id, usage_rows(project_id))


@router.get(
    "/api/xo-projects/{project_id}/usage/summary/card",
    response_model=UsageSummaryCardResponse,
)
def project_usage_summary_card(
    project_id: str,
    days: int = Query(5, ge=1, le=365),
) -> UsageSummaryCardResponse:
    """Lightweight usage widget for one project: totals and per-day cost, tokens and
    assistant messages over its sessions."""
    return _usage_views.summary_card(_usage_scope(project_id), days)


# ── /api/xo-projects/{id}/todos ──────────────────────────────────────────────


def _shape_todos(
    project_id: str, raw: Optional[dict], *, include_deleted: bool = False,
) -> TodosResponse:
    """Convert the on-disk ``todos.json`` shape to the wire shape."""
    if not raw:
        return TodosResponse(project_id=project_id, updated_at=None, sessions={})

    out_sessions: dict[str, SessionTodos] = {}
    for sid, entry in (raw.get("sessions") or {}).items():
        if not isinstance(entry, dict):
            continue
        todos: list[Todo] = []
        for t in entry.get("todos") or []:
            if not isinstance(t, dict):
                continue
            if not include_deleted and t.get("deleted_at") is not None:
                continue
            todos.append(_make_todo_model(t))
        out_sessions[str(sid)] = SessionTodos(
            runtime=str(entry.get("runtime", "")),
            source_file=None,  # never echo absolute paths back
            session_started_at=entry.get("session_started_at"),
            todos=todos,
        )

    return TodosResponse(
        project_id=project_id,
        updated_at=raw.get("updated_at"),
        sessions=out_sessions,
    )


@router.get(
    "/api/xo-projects/{project_id}/todos",
    response_model=TodosResponse,
)
def project_todos(
    project_id: str,
    include_deleted: bool = Query(
        False, description="Include soft-deleted todos (tombstones)."
    ),
) -> TodosResponse:
    """Per-session task list for one project."""
    scope = _require_project(project_id)
    try:
        raw = scope.read_todos()
    except Exception as exc:  # malformed JSON — fail closed
        raise HTTPException(
            status_code=500,
            detail={"code": "scope_unavailable",
                    "message": "todos.json is not readable."},
        ) from exc
    return _shape_todos(project_id, raw, include_deleted=include_deleted)


# ── /api/xo-projects/{id}/todos — CRUD for any runtime ──────────────────────
# EVERY agent writes todos through this API rather than touching .xo/todos.json
# directly — including runtimes with a native todo tool, whose tool calls no
# longer reach any watcher sink.


#: What an unrecognised on-disk status renders as.
_STATUS_FALLBACK = "pending"


def _coerce_status(raw: object, *, todo_id: str) -> str:
    """Map an on-disk status onto the declared vocabulary."""
    value = str(raw) if raw is not None else ""
    if value in VALID_TODO_STATUSES:
        return value
    logger.warning(
        "todo %s carries status %r, which is not in the declared "
        "vocabulary %s; rendering it as %r. Repair the row or delete it.",
        todo_id or "<no id>", value, sorted(VALID_TODO_STATUSES),
        _STATUS_FALLBACK,
    )
    return _STATUS_FALLBACK


def _make_todo_model(d: dict) -> Todo:
    todo_id = str(d.get("id", ""))
    return Todo(
        id=todo_id,
        content=str(d.get("content", "")),
        status=_coerce_status(d.get("status", _STATUS_FALLBACK), todo_id=todo_id),
        description=d.get("description"),
        active_form=d.get("active_form"),
        created_at=d.get("created_at"),
        updated_at=d.get("updated_at"),
        deleted_at=d.get("deleted_at"),
        deleted_by=d.get("deleted_by"),
    )


@router.post(
    "/api/xo-projects/{project_id}/todos",
    response_model=Todo,
    status_code=201,
)
def project_todos_create(project_id: str, body: CreateTodoRequest) -> Todo:
    """Create a new todo under the project (any runtime can call).

    ``session_id`` defaults to the ``"_project"`` pseudo-session so
    callers without a session concept don't have to invent one.
    """
    scope = _require_project(project_id)
    try:
        new = scope.create_todo(
            runtime=body.runtime,
            content=body.content,
            description=body.description,
            active_form=body.active_form,
            session_id=body.session_id,
            status=body.status,
        )
    except Exception as exc:
        # Surface validation errors from todos_store as 400; the store
        # raises TodosStoreError with .code set to a stable machine code.
        code = getattr(exc, "code", None)
        if code in {"invalid_runtime", "invalid_session_id", "invalid_value", "invalid_status"}:
            raise HTTPException(
                status_code=400,
                detail={"code": code, "message": str(exc)},
            ) from exc
        raise _todo_write_error(exc) from exc
    return _make_todo_model(new)


@router.get(
    "/api/xo-projects/{project_id}/todos/{todo_id}",
    response_model=Todo,
)
def project_todos_get(project_id: str, todo_id: str) -> Todo:
    """Fetch one todo by id."""
    scope = _require_project(project_id)
    found = scope.get_todo(todo_id)
    if found is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "todo_not_found", "message": "Todo not found."},
        )
    _, todo = found
    return _make_todo_model(todo)


@router.patch(
    "/api/xo-projects/{project_id}/todos/{todo_id}",
    response_model=Todo,
)
def project_todos_update(
    project_id: str, todo_id: str, body: UpdateTodoRequest,
) -> Todo:
    """Update fields on an existing todo. Most common: status transition
    ``pending`` → ``in_progress`` → ``completed``.
    """
    scope = _require_project(project_id)
    try:
        updated = scope.update_todo(
            todo_id,
            status=body.status,
            content=body.content,
            description=body.description,
            active_form=body.active_form,
        )
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code == "todo_not_found":
            raise HTTPException(
                status_code=404,
                detail={"code": "todo_not_found", "message": "Todo not found."},
            ) from exc
        if code in {"invalid_status", "invalid_value"}:
            raise HTTPException(
                status_code=400,
                detail={"code": code, "message": str(exc)},
            ) from exc
        raise _todo_write_error(exc) from exc
    return _make_todo_model(updated)


@router.delete(
    "/api/xo-projects/{project_id}/todos/{todo_id}",
    response_model=DeleteTodoResponse,
)
def project_todos_delete(
    project_id: str,
    todo_id: str,
    runtime: Optional[str] = Query(
        default=None,
        description=(
            "Calling runtime, recorded as the tombstone's `deleted_by`. "
            "Optional; the todo is tombstoned either way. Same charset as "
            "the required `runtime` on create."
        ),
    ),
) -> DeleteTodoResponse:
    """
    Soft delete — the record is tombstoned (``deleted_at`` set), never removed,
    so it cannot come back and the history stays readable.
    """
    scope = _require_project(project_id)
    try:
        deleted = scope.delete_todo(todo_id, deleted_by=runtime)
    except Exception as exc:
        # An invalid ``runtime`` is a caller error, not a write failure.
        if getattr(exc, "code", None) == "invalid_runtime":
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_runtime", "message": str(exc)},
            ) from exc
        raise _todo_write_error(exc) from exc
    return DeleteTodoResponse(project_id=project_id, todo_id=todo_id, deleted=deleted)


def _todo_write_error(exc: Exception) -> HTTPException:
    """A refused ``todos.json`` (unparseable, e.g. merge conflict markers, or
    a newer schema) is a 409 with the shared document message; anything else
    stays the 500 it always was."""
    return _store_error(
        exc,
        failure="todos.json write failed.",
        document="todos.json",
        not_found=("todo_not_found", "Todo not found."),
        caller_errors=frozenset(),
    )


#: Store codes that mean *the document on disk cannot be acted on*, with the
#: message served in their place. Shared by every authored document.
_DOCUMENT_ERRORS: dict[str, str] = {
    "corrupt_document": (
        "{document} is not a readable document of its kind. It is refused "
        "rather than read as empty or overwritten, so nothing it holds is "
        "discarded. Repair or move the file."
    ),
    "unsupported_schema": (
        "{document} declares a schema version this Space does not write. "
        "It is refused rather than rewritten, so no key a newer version added "
        "is silently dropped. Upgrade the Space, or restore the document."
    ),
}


def _store_error(
    exc: Exception,
    *,
    failure: str,
    document: str,
    not_found: tuple[str, str],
    caller_errors: frozenset[str],
    conflicts: frozenset[str] = frozenset(),
) -> HTTPException:
    """Map a store's ``(code, message)`` failure onto its HTTP answer."""
    code = getattr(exc, "code", None)
    if code == not_found[0]:
        return HTTPException(
            status_code=404, detail={"code": code, "message": not_found[1]},
        )
    if code in caller_errors:
        return HTTPException(
            status_code=400, detail={"code": code, "message": str(exc)},
        )
    if code in conflicts:
        # The store's message names no path and says what to do instead, which
        # a generic 409 could not, so it is served as written.
        return HTTPException(
            status_code=409, detail={"code": code, "message": str(exc)},
        )
    if code in _DOCUMENT_ERRORS:
        # The store's message names the path; log it, don't serve it.
        logger.error("%s refused (%s): %s", document, code, exc)
        return HTTPException(
            status_code=409,
            detail={
                "code": code,
                "message": _DOCUMENT_ERRORS[code].format(document=document),
            },
        )
    return HTTPException(
        status_code=500,
        detail={"code": "scope_unavailable", "message": failure},
    )


def _issue_choice(
    row: dict, field: str, allowed: frozenset[str],
) -> Optional[str]:
    """A mirror row's enum value, or ``None`` when this Space doesn't know it.

    ``None``, not ``open``: inventing a state for a row we cannot read would
    be a claim about the issue."""
    raw = row.get(field)
    if raw is None or str(raw) in allowed:
        return raw if raw is None else str(raw)
    logger.warning(
        "mirror row %s carries %s %r, which is not one of %s; serving none.",
        row.get("node_id") or "<no id>", field, raw, sorted(allowed),
    )
    return None


# ── /api/xo-projects/{id}/github/issues — the mirror ────────────────────────
# GitHub is read-only to this system, and the poller is the mirror's only
# writer; this route reads it.


#: The cold-mirror fetch's bounds (issuesplan I1/Phase 2).
_COLD_FETCH_PAGES = 1

#: **Eight seconds**, chosen against the two facts that bound it: the poller
#: runs on a 60 s interval, so a caller who times out here waits at most one
#: tick for the same data to arrive anyway; and the ``gh`` client carries its
#: own timeout, so this is the ceiling on the *request*, not on the subprocess.
_COLD_FETCH_TIMEOUT_S = 8.0


def _issues_state(
    *,
    repo: Optional[str],
    mirror: Optional[dict],
    error: Optional[GithubMirrorError],
    rows: int,
) -> str:
    """Which of the empty states this answer is (issuesplan I3)."""
    if not repo:
        return "no_remote"
    if rows:
        return "ok"
    if error is not None:
        return "error"
    doc = mirror or {}
    if doc.get("issues_enabled") is False:
        return "issues_disabled"
    if not doc.get("fetched_at"):
        return "never_polled"
    return "empty"


def _issue_number(row: dict) -> int:
    """A row's issue number, or ``0`` when it does not have a usable one."""
    number = row.get("number")
    if isinstance(number, int) and not isinstance(number, bool) and number > 0:
        return number
    return 0


def _issue_model(row: dict) -> GithubIssue:
    """One mirror row on the wire, tolerating a row that is not quite right."""
    node_id = str(row.get("node_id") or "")
    assignees = []
    raw_assignees = row.get("assignees")
    for person in raw_assignees if isinstance(raw_assignees, list) else []:
        if not isinstance(person, dict):
            continue
        login = person.get("login")
        if isinstance(login, str) and login:
            avatar = person.get("avatar_url")
            assignees.append(GithubIssueAssignee(
                login=login,
                avatar_url=avatar if isinstance(avatar, str) else None,
            ))
    labels = row.get("labels")
    return GithubIssue(
        node_id=node_id,
        number=_issue_number(row),
        title=str(row.get("title") or ""),
        state=_issue_choice(row, "state", _ISSUE_STATES),
        state_reason=_issue_choice(row, "state_reason", _ISSUE_STATE_REASONS),
        assignees=assignees,
        # ``None`` on a row written before the poll fetched labels: an empty
        # list would be the claim that the issue has none.
        labels=(
            [str(x) for x in labels] if isinstance(labels, list) else None
        ),
        url=str(row.get("url") or ""),
        updated_at=row.get("updated_at") if isinstance(row.get("updated_at"), str) else None,
        author=_issue_author(row.get("author")),
        comment_count=(
            row["comment_count"]
            if isinstance(row.get("comment_count"), int)
            and not isinstance(row.get("comment_count"), bool) else None
        ),
    )


def _issue_author(value: object) -> Optional[GithubIssueAssignee]:
    """A mirror row's ``author``, or ``None``."""
    if not isinstance(value, dict) or not isinstance(value.get("login"), str) or not value["login"]:
        return None
    avatar = value.get("avatar_url")
    return GithubIssueAssignee(login=value["login"], avatar_url=avatar if isinstance(avatar, str) else None)


@router.get(
    "/api/xo-projects/{project_id}/github/issues",
    response_model=GithubIssuesResponse,
)
async def project_github_issues(
    project_id: str,
    refresh: bool = Query(
        default=False,
        description=(
            "Force a refresh before answering, even when the mirror is warm. "
            "The cold-mirror fetch below happens without it."
        ),
    ),
) -> GithubIssuesResponse:
    """The GitHub issue mirror for this project."""
    scope = _require_project(project_id)
    mirror = scope.read_github_mirror()

    # **The cold-mirror fetch (I1).** Before this, the first request for a
    # project's issues could only ever answer "nothing": the mirror is written
    # by the background loop, so data appeared on a *later* request, >=60s on,
    # and >=80s after a restart.
    if refresh or not (mirror or {}).get("fetched_at"):
        outcome = await github_poller.poll_project_now(
            project_id,
            max_pages_override=_COLD_FETCH_PAGES,
            timeout=_COLD_FETCH_TIMEOUT_S,
        )
        if outcome.polled:
            mirror = scope.read_github_mirror()
    rows = sorted(
        mirror_issues(mirror).values(),
        key=lambda row: (str(row.get("updated_at") or ""), _issue_number(row)),
        reverse=True,
    )
    models = [_issue_model(row) for row in rows]

    error = None
    raw_error = (mirror or {}).get("error")
    if isinstance(raw_error, dict) and isinstance(raw_error.get("kind"), str):
        error = GithubMirrorError(
            kind=str(raw_error.get("kind")),
            message=str(raw_error.get("message") or raw_error.get("kind")),
            at=raw_error.get("at") if isinstance(raw_error.get("at"), str) else None,
        )

    fetched_at = (mirror or {}).get("fetched_at")
    repo = scope.github_repo()
    return GithubIssuesResponse(
        project_id=project_id,
        # The project's own remote, not the mirror's ``repo``: they differ
        # exactly when the remote has changed under a mirror the poller has not
        # reseeded yet, and the honest answer to "which repo is this project"
        # is the project's.
        repo=repo,
        fetched_at=fetched_at if isinstance(fetched_at, str) else None,
        error=error,
        issues=models,
        untracked=sum(1 for row in models if row.state == "open"),
        state=_issues_state(
            repo=repo, mirror=mirror, error=error, rows=len(models),
        ),
    )


# ── /api/xo-projects/{id}/peers — the collaborator roster ───────────────────
# ``<project>/.xo/peers.json`` shipped in the project template as a stub with a
# schema already written and **no writer anywhere in the tree**.


#: Store codes that mean *the caller asked for something invalid* — 400 with
#: the store's own message, which names the field and the constraint and is
#: therefore worth forwarding rather than replacing.
_PEER_CALLER_ERRORS: frozenset[str] = frozenset({
    "invalid_user_id",
    "invalid_role",
    "invalid_label",
    "invalid_endpoint",
    "invalid_value",
})


def _peer_error(exc: Exception, *, failure: str) -> HTTPException:
    """Map a ``PeersStoreError`` onto its HTTP answer."""
    return _store_error(
        exc,
        failure=failure,
        document="peers.json",
        not_found=("peer_not_found", "Peer not found."),
        caller_errors=_PEER_CALLER_ERRORS,
        conflicts=frozenset({"peer_exists"}),
    )


def _make_peer_model(d: dict) -> Peer:
    """Shape one stored record for the wire."""
    role = d.get("role")
    if role not in _PEER_ROLES:
        logger.warning(
            "peer %s carries role %r, which is not in the declared vocabulary "
            "%s; rendering it as 'viewer', the least privileged role. Repair "
            "the record.",
            d.get("user_id") or "<no user_id>", role, sorted(_PEER_ROLES),
        )
        role = "viewer"
    return Peer(
        user_id=str(d.get("user_id", "")),
        role=role,
        added_at=d.get("added_at"),
        endpoint=d.get("endpoint"),
        label=d.get("label"),
    )


@router.get(
    "/api/xo-projects/{project_id}/peers",
    response_model=PeersResponse,
)
def project_peers(
    project_id: str,
    role: Optional[str] = Query(
        default=None, description="Filter to `owner`, `collaborator` or `viewer`."
    ),
) -> PeersResponse:
    """Everyone this project is shared with, oldest first."""
    scope = _require_project(project_id)
    try:
        updated_at, peers = scope.read_peer_roster(role=role)
    except Exception as exc:
        raise _peer_error(exc, failure="peers.json is not readable.") from exc
    return PeersResponse(
        project_id=project_id,
        updated_at=updated_at,
        peers=[_make_peer_model(row) for row in peers],
    )


@router.post(
    "/api/xo-projects/{project_id}/peers",
    response_model=Peer,
    status_code=201,
)
def project_peers_create(project_id: str, body: CreatePeerRequest) -> Peer:
    """Add a collaborator to the roster."""
    scope = _require_project(project_id)
    try:
        new = scope.create_peer(
            user_id=body.user_id,
            role=body.role,
            label=body.label,
            endpoint=body.endpoint,
        )
    except Exception as exc:
        raise _peer_error(exc, failure="peers.json write failed.") from exc
    return _make_peer_model(new)


@router.get(
    "/api/xo-projects/{project_id}/peers/{user_id}",
    response_model=Peer,
)
def project_peers_get(project_id: str, user_id: str) -> Peer:
    """Fetch one peer by ``user_id``."""
    scope = _require_project(project_id)
    try:
        found = scope.get_peer(user_id)
    except Exception as exc:
        raise _peer_error(exc, failure="peers.json is not readable.") from exc
    if found is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "peer_not_found", "message": "Peer not found."},
        )
    return _make_peer_model(found)


@router.patch(
    "/api/xo-projects/{project_id}/peers/{user_id}",
    response_model=Peer,
)
def project_peers_update(
    project_id: str, user_id: str, body: UpdatePeerRequest,
) -> Peer:
    """Change a peer's ``role``, ``label`` or ``endpoint``."""
    scope = _require_project(project_id)
    try:
        updated = scope.update_peer(user_id, **body.store_kwargs())
    except Exception as exc:
        raise _peer_error(exc, failure="peers.json write failed.") from exc
    return _make_peer_model(updated)


@router.delete(
    "/api/xo-projects/{project_id}/peers/{user_id}",
    response_model=DeletePeerResponse,
)
def project_peers_delete(project_id: str, user_id: str) -> DeletePeerResponse:
    """Remove a collaborator. **A hard delete — there is no tombstone.**"""
    scope = _require_project(project_id)
    try:
        deleted = scope.delete_peer(user_id)
    except Exception as exc:
        raise _peer_error(exc, failure="peers.json write failed.") from exc
    return DeletePeerResponse(
        project_id=project_id, user_id=user_id, deleted=deleted,
    )


# ── /api/xo-projects/{id}/activity ───────────────────────────────────────────


def _shape_activity(project_id: str, raw: Optional[dict]) -> ActivityResponse:
    if not raw:
        return ActivityResponse(project_id=project_id, updated_at=None, open_sessions=[])

    open_sessions: list[OpenSession] = []
    for s in raw.get("open_sessions") or []:
        if not isinstance(s, dict):
            continue
        # Pydantic's extra="forbid" handles the allowlist; we only
        # pre-check required keys (schema requires them but a fresh-
        # boot empty file may omit). Missing required field → skip
        # the row.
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
                )
            )
        except (KeyError, ValueError):
            continue

    return ActivityResponse(
        project_id=project_id,
        updated_at=raw.get("updated_at"),
        open_sessions=open_sessions,
    )


@router.get(
    "/api/xo-projects/{project_id}/activity",
    response_model=ActivityResponse,
)
def project_activity(project_id: str) -> ActivityResponse:
    """Live presence — which sessions are open in this project right now.

    Empty ``{open_sessions: []}`` when the watcher hasn't written the
    machine-local presence snapshot yet. AGENTS.md's boot ritual calls
    this endpoint to answer "is anyone else working here right now?".
    """
    scope = _require_project(project_id)
    try:
        raw = scope.read_activity()
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail={"code": "scope_unavailable",
                    "message": "activity state is not readable."},
        ) from exc
    return _shape_activity(project_id, raw)


@router.get(
    "/api/xo-projects/{project_id}/usage/analytics",
    response_model=UsageAnalyticsResponse,
)
def project_usage_analytics(
    project_id: str,
    days: Optional[int] = Query(None, ge=1, le=365),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
) -> UsageAnalyticsResponse:
    """Per-project analytics dashboard. Shape mirrors ``/api/usage/analytics``."""
    _check_dates(start, end)
    return _usage_views.analytics(_usage_scope(project_id), days, start, end)


@router.get(
    "/api/xo-projects/{project_id}/usage/sessions",
    response_model=SessionListResponse,
)
def project_usage_sessions(
    project_id: str,
    agent_id: Optional[str] = Query(None),
) -> SessionListResponse:
    """List sessions for one project. Mirrors ``/api/usage/sessions``."""
    return _usage_views.sessions(_usage_scope(project_id), agent_id=agent_id)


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


@router.get(
    "/api/xo-projects/{project_id}/usage/sessions/{session_id}",
    response_model=SessionCostSummary,
)
def project_usage_one_session(
    project_id: str,
    session_id: str,
) -> SessionCostSummary:
    """Single-session detail. ``session_id`` accepts either the composite key
    (``claude:blackhole:web:67a1ac06``) or the runtime's own session id."""
    _require_project(project_id)
    rows = usage_rows(project_id)
    row = rows.get(session_id) or next((r for r in rows.values()
                                        if session_id in (r["nativeSessionId"], r["sessionId"])), {})
    return _usage_views.one_session(_usage_views.Scope(project_id, rows), row.get("nativeSessionId") or session_id)


# ── /api/xo-projects/{id}/timeline ───────────────────────────────────────────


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
