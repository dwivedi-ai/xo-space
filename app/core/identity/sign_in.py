"""Who is signed in to XO: the token Space calls XO's server with. The routes are in app/routers/auth.py."""

import datetime
import json
import logging
import os
import threading
from typing import Any, Dict, Optional

from app.core.storage.atomic_write import write_text_durable
from app.core.storage.layout import ensure_parent_dir, secrets_dir

log = logging.getLogger(__name__)

# Clerk user API key (long-lived). When set, used as Bearer token for all chat API calls;
# no consume flow. When not set, auth uses XO_AUTH_SESSION_ID + XO_POLL_TOKEN and consume.
# Requires xo-swarm-api to verify Clerk API keys (Bearer ak_xxx).
XO_API_KEY = os.getenv("XO_API_KEY", "").strip() or None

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
