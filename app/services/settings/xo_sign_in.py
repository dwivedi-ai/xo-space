"""Completing a browser sign-in to XO: the one-time token becomes the access token Space keeps."""

from __future__ import annotations

from typing import Any

from app.core.identity.sign_in import set_auth_token
from app.integrations.swarm_api import auth as swarm_auth


class SignInFailed(Exception):
    """``status_code`` and ``detail`` are what the /xo-auth route answers with."""

    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


class XOUnreachable(SignInFailed):
    """XO gave no answer at all, so asking again later can still work."""


async def consume_auth_flow(auth_session_id: str, poll_token: str) -> dict[str, Any]:
    """Call XO's consume endpoint and keep the returned access token, in memory and in its file
    (``app/core/identity/sign_in.py``)."""
    res = await swarm_auth.browser_auth_consume(auth_session_id, poll_token)
    if res.offline or res.unauthenticated:
        raise (XOUnreachable if res.offline else SignInFailed)(
            500, {"error": f"Failed to consume auth flow: {res.detail}"})
    if not res.ok:
        raise SignInFailed(res.status, {"error": "Failed to consume auth flow", "upstream": res.text})
    result = res.data if isinstance(res.data, dict) else {}
    access_token = result.get("access_token")
    if not access_token:
        raise SignInFailed(500, {"error": "No access token in consume response"})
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
