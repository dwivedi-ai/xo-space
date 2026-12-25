"""
Auth router and auth-state helpers for XO Space API.
"""

import datetime
import json
import logging
import os
import threading
from typing import Optional, Dict, Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from services.storage.atomic_write import write_text_durable
from services.storage.layout import ensure_parent_dir, secrets_dir
from services.swarm_api import auth as swarm_auth

log = logging.getLogger(__name__)

# Clerk user API key (long-lived). When set, used as Bearer token for all chat API calls;
# no consume flow. When not set, auth uses XO_AUTH_SESSION_ID + XO_POLL_TOKEN and consume.
# Requires xo-swarm-api to verify Clerk API keys (Bearer ak_xxx).
XO_API_KEY = os.getenv("XO_API_KEY", "").strip() or None

# The browser-auth handshake and token validation calls live in
# services/swarm_api/auth.py (the one swarm door); this module owns the
# token STATE and the /xo-auth routes.


auth_lock = threading.Lock()
auth_state: Dict[str, Any] = {
    "access_token": None,
    "refresh_token": None,
    "expires_at": None,
    "user_id": None,
    "auth_session_id": None,
}

#: What a restart needs of a browser sign-in. The refresh token stays out: nothing uses it.
_SAVED = ("access_token", "expires_at", "user_id", "auth_session_id")
_read_from: Optional[str] = None    # the file already read into auth_state


def session_file():
    """The saved browser sign-in, beside the other credentials (owner-only)."""
    return secrets_dir() / "xo-session.json"


def _read_saved() -> None:
    """Take up the sign-in an earlier run saved, once, unless it has expired.
    Called with ``auth_lock`` held."""
    global _read_from
    path = session_file()
    if _read_from == str(path):
        return
    _read_from = str(path)
    if auth_state["access_token"]:
        return
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(saved, dict) or not isinstance(saved.get("access_token"), str):
            raise ValueError("not a saved sign-in")
        ends = saved.get("expires_at")
        if ends and datetime.datetime.fromisoformat(ends) <= datetime.datetime.now(datetime.timezone.utc):
            path.unlink(missing_ok=True)
            return
    except FileNotFoundError:
        return
    except (OSError, ValueError, TypeError) as exc:     # never the content: it holds the token
        log.warning("the saved XO sign-in %s can't be used (%s); sign in again", path, type(exc).__name__)
        return
    auth_state.update({key: saved.get(key) for key in _SAVED})


def _save() -> None:
    """Keep the sign-in for the next start. Failing that, it lasts until this
    server stops, as the log says. Called with ``auth_lock`` held."""
    global _read_from
    path = session_file()
    _read_from = str(path)
    try:
        ensure_parent_dir(path)
        write_text_durable(path, json.dumps({key: auth_state[key] for key in _SAVED}, indent=2) + "\n")
    except OSError as exc:
        log.warning("the XO sign-in couldn't be saved to %s (%s); a restart will ask for it again", path, exc)


def set_auth_token(
    access_token: str,
    refresh_token: Optional[str] = None,
    expires_in: Optional[int] = None,
    user_id: Optional[str] = None,
    auth_session_id: Optional[str] = None,
) -> None:
    """Store active auth token for outbound requests to xo-swarm-api."""
    expires_at = None
    if expires_in:
        expires_at = (
            datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=expires_in)
        ).isoformat()
    with auth_lock:
        auth_state["access_token"] = access_token
        auth_state["refresh_token"] = refresh_token
        auth_state["expires_at"] = expires_at
        auth_state["user_id"] = user_id
        auth_state["auth_session_id"] = auth_session_id
        _save()


def clear_auth_token() -> None:
    """Clear active auth token state."""
    with auth_lock:
        auth_state["access_token"] = None
        auth_state["refresh_token"] = None
        auth_state["expires_at"] = None
        auth_state["user_id"] = None
        auth_state["auth_session_id"] = None
        try:
            session_file().unlink(missing_ok=True)
        except OSError as exc:
            log.warning("the saved XO sign-in %s couldn't be removed: %s", session_file(), exc)


def get_auth_token() -> Optional[str]:
    """
    Get active access token for outbound calls to xo-swarm-api.
    When XO_API_KEY is set it is used (no consume). Otherwise the token of the browser sign-in.
    """
    if XO_API_KEY:
        return XO_API_KEY
    with auth_lock:
        _read_saved()
        return auth_state.get("access_token")


def get_auth_state() -> Dict[str, Any]:
    """Return a safe auth state snapshot (without exposing token value)."""
    with auth_lock:
        _read_saved()
        token = auth_state.get("access_token")
    # When XO_API_KEY is set it is used for all requests; otherwise session token from consume.
    source = "api_key" if XO_API_KEY else ("session" if token else "none")
    effective_token = XO_API_KEY or token
    with auth_lock:
        return {
            "authenticated": bool(effective_token),
            "user_id": auth_state.get("user_id"),
            "expires_at": auth_state.get("expires_at"),
            "auth_session_id": auth_state.get("auth_session_id"),
            "token_source": source,
        }


class XOAuthStartRequest(BaseModel):
    """Start browser auth flow via xo-swarm-api."""

    scopes: Optional[str] = None
    client_reference: Optional[str] = None


class XOAuthConsumeRequest(BaseModel):
    """Consume completed browser auth flow."""

    auth_session_id: Optional[str] = None
    poll_token: Optional[str] = None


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
