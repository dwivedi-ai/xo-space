"""What every project-activity route file uses: the project or a 404, and a store failure as an answer."""

from __future__ import annotations

import logging

from fastapi import HTTPException

from services.cowork_agent import scopes

logger = logging.getLogger(__name__)


def _require_project(project_id: str) -> scopes.VisualizerScope:
    """Resolve a project-scope visualizer handle or 404."""
    scope = scopes.resolve_scope("xo-projects-visualizer", project_id)
    if not scope.project_exists():
        raise HTTPException(
            status_code=404,
            detail={"code": "project_not_found", "message": "Project not found."},
        )
    return scope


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
