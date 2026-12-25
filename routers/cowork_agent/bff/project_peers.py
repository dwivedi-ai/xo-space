"""The people on a project (``/api/xo-projects/{id}/peers``, kept in ``.xo/peers.json``)."""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from app.schemas.projects.activity import (
    CreatePeerRequest,
    DeletePeerResponse,
    Peer,
    PeersResponse,
    UpdatePeerRequest,
)
from routers.cowork_agent.bff._visualizer_errors import _require_project, _store_error
from services.cowork_agent.visualizer.peers_store import VALID_ROLES as _PEER_ROLES

logger = logging.getLogger(__name__)

router = APIRouter()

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
