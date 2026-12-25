"""The routes that sign Space in to XO (/xo-auth). The sign-in itself is kept by app/core/identity/sign_in.py."""

import os
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException

from app.core.identity.sign_in import auth_lock, auth_state, clear_auth_token, get_auth_state, get_auth_token, set_auth_token
from app.integrations.swarm_api import auth as swarm_auth
from app.schemas.auth import XOAuthConsumeRequest, XOAuthStartRequest


router = APIRouter(prefix="/xo-auth", tags=["auth"])


def resolve_consume_credentials(
    auth_session_id: Optional[str], poll_token: Optional[str]
) -> tuple[str, str]:
    """
    Resolve consume credentials with body-first, env-fallback strategy.
    """
    resolved_auth_session_id = (auth_session_id or "").strip() or os.getenv(
        "XO_AUTH_SESSION_ID", ""
    ).strip()
    resolved_poll_token = (poll_token or "").strip() or os.getenv(
        "XO_POLL_TOKEN", ""
    ).strip()
    if not resolved_auth_session_id or not resolved_poll_token:
        raise HTTPException(
            status_code=400,
            detail={
                "error": (
                    "Missing auth_session_id/poll_token. "
                    "Provide in request body or set XO_AUTH_SESSION_ID and XO_POLL_TOKEN."
                )
            },
        )
    return resolved_auth_session_id, resolved_poll_token


class XOUnreachable(HTTPException):
    """XO gave no answer at all, so asking again later can still work."""


async def consume_auth_flow(auth_session_id: str, poll_token: str) -> Dict[str, Any]:
    """
    Call XO consume endpoint and keep the returned access token, in memory and in :func:`session_file`.
    """
    res = await swarm_auth.browser_auth_consume(auth_session_id, poll_token)
    if res.offline or res.unauthenticated:
        raise (XOUnreachable if res.offline else HTTPException)(
            status_code=500, detail={"error": f"Failed to consume auth flow: {res.detail}"}
        )
    if not res.ok:
        raise HTTPException(
            status_code=res.status,
            detail={"error": "Failed to consume auth flow", "upstream": res.text},
        )
    result = res.data if isinstance(res.data, dict) else {}
    access_token = result.get("access_token")
    if not access_token:
        raise HTTPException(
            status_code=500, detail={"error": "No access token in consume response"}
        )
    set_auth_token(
        access_token=access_token,
        refresh_token=result.get("refresh_token"),
        expires_in=result.get("expires_in"),
        user_id=result.get("user_id"),
        auth_session_id=result.get("auth_session_id"),
    )
    return {
        "success": True,
        "message": "Authentication completed and token stored",
        "user_id": result.get("user_id"),
        "expires_in": result.get("expires_in"),
        "scope": result.get("scope"),
    }


@router.post("/start")
async def xo_auth_start(data: XOAuthStartRequest):
    """
    Start XO backend browser auth flow.
    Returns authorize_url + auth_session_id + poll_token.
    """
    res = await swarm_auth.browser_auth_start(data.scopes, data.client_reference)
    if res.offline or res.unauthenticated:
        raise HTTPException(
            status_code=500, detail={"error": f"Failed to start auth flow: {res.detail}"}
        )
    if not res.ok:
        raise HTTPException(
            status_code=res.status,
            detail={"error": "Failed to start auth flow", "upstream": res.text},
        )
    return res.data


@router.get("/status/{auth_session_id}")
async def xo_auth_status(auth_session_id: str, poll_token: str):
    """Poll XO backend auth flow status."""
    res = await swarm_auth.browser_auth_status(auth_session_id, poll_token)
    if res.offline or res.unauthenticated:
        raise HTTPException(
            status_code=500, detail={"error": f"Failed to check auth status: {res.detail}"}
        )
    if not res.ok:
        raise HTTPException(
            status_code=res.status,
            detail={"error": "Failed to check auth status", "upstream": res.text},
        )
    return res.data


@router.post("/consume")
async def xo_auth_consume(data: XOAuthConsumeRequest):
    """
    Consume auth flow and keep the token for outgoing XO backend calls.

    Request body values take precedence. If missing, fallback to env:
    - XO_AUTH_SESSION_ID
    - XO_POLL_TOKEN
    """
    auth_session_id, poll_token = resolve_consume_credentials(
        data.auth_session_id, data.poll_token
    )
    return await consume_auth_flow(auth_session_id, poll_token)


@router.get("/whoami")
async def xo_auth_whoami():
    """
    Validate stored token against XO backend /get-user-id endpoint.
    """
    if not get_auth_token():
        raise HTTPException(
            status_code=401,
            detail={"error": "No stored access token. Complete /xo-auth flow first."},
        )
    res = await swarm_auth.get_user_id()
    if res.offline or res.unauthenticated:
        raise HTTPException(
            status_code=500, detail={"error": f"Failed to validate token: {res.detail}"}
        )
    if not res.ok:
        raise HTTPException(
            status_code=res.status,
            detail={"error": "Token validation failed", "upstream": res.text},
        )
    data = res.data if isinstance(res.data, dict) else {}
    with auth_lock:
        auth_state["user_id"] = data.get("user_id")
    return {"success": True, "user_id": data.get("user_id")}


@router.get("/state")
async def xo_auth_state():
    """Get current auth state (safe view)."""
    return get_auth_state()


@router.post("/logout")
async def xo_auth_logout():
    """Clear stored auth token state."""
    clear_auth_token()
    return {"success": True, "message": "Auth token cleared"}
