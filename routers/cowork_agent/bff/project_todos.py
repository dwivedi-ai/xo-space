"""A project's todos (``/api/xo-projects/{id}/todos``).

Every agent writes todos through this API rather than touching .xo/todos.json directly, including runtimes
with a native todo tool, whose tool calls no longer reach any watcher sink.
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from app.schemas.projects.activity import (
    CreateTodoRequest,
    DeleteTodoResponse,
    SessionTodos,
    Todo,
    TodosResponse,
    UpdateTodoRequest,
)
from routers.cowork_agent.bff._visualizer_errors import _require_project, _store_error
from services.cowork_agent.visualizer.todo_status import VALID_TODO_STATUSES

logger = logging.getLogger(__name__)

router = APIRouter()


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
