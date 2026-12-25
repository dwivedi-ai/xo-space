"""The Composio session agents use, and the tokens that let them in: made, kept on disk, renewed."""

from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from typing import Any, Optional

from services.cowork_agent.connectors.composio import accounts
from services.cowork_agent.connectors.composio import byo_key, paths
from services.cowork_agent.connectors.composio import client as swarm_client
from services.cowork_agent.connectors.composio.accounts import (
    TOOLKITS, _attr, multi_account_config, _require_user_id,
)

log = logging.getLogger("services.cowork_agent.connectors.composio.service")

# The store lives in the user's config directory, never the checkout (see paths.py).
# Resolved once at import; use sites read this global rather than re-resolving, which is
# what keeps `patch.object(service, "_SESSIONS_PATH", ...)` a working test seam.
_SESSIONS_PATH = paths.store_dir() / "sessions.json"
_LEGACY_SESSIONS_PATHS = (paths.legacy_checkout_path("composio_sessions.json"),)

# v5: the swarm/XO-session path is gone. Composio is addressed with the user's own key
# (:mod:`.byo_key`), so the store is stamped with the key's fingerprint (``backend``) and
# the local ``user_id``. A store from v4 or below belonged to the shared org project and
# its session cannot be reached with this key, so it is discarded — but its proxy tokens
# are carried forward so agents' MCP configs keep working across the switch.
STORE_VERSION = 5

_SESSION_ID: Optional[str] = None
_PROXY_TOKENS: set[str] = set()
_STORE_ACCOUNT: Optional[str] = None
_SESSIONS_LOADED = False

# Session ids from a store this pod will not adopt. Composio sessions never expire, so
# they would linger server-side forever. Drained by the boot sweep, never by whoever loads
# the store first: that is the MCP hot path and it must not touch the network.
_ORPHANED_SESSION_IDS: list[str] = []

# The router and the MCP proxy run the session functions on worker threads (the SDK
# blocks), so they can overlap. Each one reads the session id, calls Composio, then
# writes it back; unguarded, two callers finding no session would both mint one and one
# would leak. Re-entrant because sync_session falls back to invalidate_session.
_SESSION_LOCK = threading.RLock()


class NoToolkitsEnabled(RuntimeError):
    """This workspace has not enabled any toolkit, so it has no session.

    Not an error condition so much as a state: connections are account-wide and every
    workspace opts in to the ones it wants (see :mod:`.space_scope`). Carried as an
    exception because the MCP proxy has to answer *something*, and "no connectors are
    enabled in this workspace" is a far better answer than an empty tool list that looks
    like a broken integration.
    """


def _backend_stamp() -> str:
    """Which Composio project this store belongs to: the active key's fingerprint.

    A session minted under one key is invalid under another, so a store whose stamp does
    not match the live key must drop its session (its proxy tokens are kept). ``"none"``
    when no key is set, so a store written with no key is not mistaken for a keyed one.
    """
    key = byo_key.api_key()
    return "local:" + byo_key.fingerprint(key) if key else "none"


def _load_store() -> tuple[Optional[str], Optional[str], Optional[str], set[str]]:
    """Read the store, returning ``(backend, account, session_id, proxy_tokens)``.

    One read serves every field, so the tokens and the stamp that vouches for them come
    from the same document; the hot path (:func:`account_for_proxy_token_local`) calls
    this without a lock, which is safe because :func:`write_json_atomic` replaces the
    file in one ``os.replace``.

    A store below :data:`STORE_VERSION` (the swarm/XO era) is discarded: its session was
    minted in the shared org project and cannot be used with this key. The session id is
    parked in :data:`_ORPHANED_SESSION_IDS` (best-effort delete by the boot sweep, though
    a different key cannot delete it), but its ``proxy_tokens`` are returned so agents
    keep their MCP URLs. ``backend`` comes back ``None`` for such a store so the caller
    drops the session but adopts the tokens.
    """
    from services.cowork_agent.visualizer.reader import read_json

    paths.migrate_legacy(_SESSIONS_PATH, _LEGACY_SESSIONS_PATHS, mode=0o600)
    data = read_json(_SESSIONS_PATH)
    if not isinstance(data, dict):
        return None, None, None, set()
    try:
        version = int(data.get("version") or 0)
    except (TypeError, ValueError):
        version = 0

    raw_tokens = data.get("proxy_tokens")
    tokens = {
        str(t) for t in raw_tokens if isinstance(t, str) and t
    } if isinstance(raw_tokens, list) else set()

    if version < STORE_VERSION:
        session_id = str(data.get("session") or "").strip()
        if session_id and session_id not in _ORPHANED_SESSION_IDS:
            _ORPHANED_SESSION_IDS.append(session_id)
        # v3 and below kept a per-principal `sessions` map; queue those too.
        sessions = data.get("sessions")
        if isinstance(sessions, dict):
            for sid in sessions.values():
                if isinstance(sid, str) and sid and sid not in _ORPHANED_SESSION_IDS:
                    _ORPHANED_SESSION_IDS.append(sid)
        log.info(
            "composio: discarding a v%d session store (its session belonged to the "
            "shared org project); carrying its proxy tokens forward.", version,
        )
        return None, None, None, tokens

    backend = str(data.get("backend") or "").strip() or None
    account = str(data.get("account_id") or "").strip() or None
    session_id = str(data.get("session") or "").strip() or None
    return backend, account, session_id, tokens


def _ensure_sessions_loaded() -> None:
    """Populate the in-memory mirrors from disk. No network.

    Proxy tokens are always adopted (they are this pod's own local secrets and stay valid
    across a key change), but the stored session is adopted only when its ``backend``
    stamp matches the live key: a session from a different key cannot be used, so it is
    parked for the boot sweep and a fresh one is minted on demand.
    """
    global _SESSIONS_LOADED, _SESSION_ID, _STORE_ACCOUNT
    if _SESSIONS_LOADED:
        return
    try:
        backend, account, session_id, tokens = _load_store()
    except Exception as exc:
        log.warning("composio: could not read session store: %s", exc)
        _SESSIONS_LOADED = True
        return

    _PROXY_TOKENS.update(tokens)
    if backend is not None and backend == _backend_stamp():
        _SESSION_ID = session_id
        if account:
            _STORE_ACCOUNT = account
        _SESSIONS_LOADED = True
        return

    # A session from another key (or a discarded pre-v5 store): keep the tokens, drop
    # the session.
    if session_id and session_id not in _ORPHANED_SESSION_IDS:
        _ORPHANED_SESSION_IDS.append(session_id)
    _SESSIONS_LOADED = True
    # Re-stamp the on-disk store under the live key so the stale document (and its dead
    # session) is replaced; the carried-forward tokens are re-persisted.
    if tokens:
        _persist_session_id(None)


def _write_store(mutate) -> None:
    """Lock, re-read, mutate, atomically replace.

    ``mutate(session_id, tokens) -> (session_id, tokens)`` sees what is on disk, not the
    in-memory mirror, so two processes sharing a store converge instead of clobbering.

    The document is stamped with the live key's ``backend`` fingerprint and the local
    ``user_id``. A document on disk whose ``backend`` differs (a different key, or a
    pre-v5 store) keeps its proxy tokens but drops its session, so agents' MCP URLs
    survive a key change while a stale session does not.
    """
    global _STORE_ACCOUNT
    from services.cowork_agent.visualizer.atomic_write import write_json_atomic
    from services.cowork_agent.visualizer.flock import locked

    backend = _backend_stamp()
    account = _STORE_ACCOUNT or byo_key.user_id()
    try:
        # Before the lock: the sentinel is keyed on the store's absolute path.
        paths.migrate_legacy(_SESSIONS_PATH, _LEGACY_SESSIONS_PATHS, mode=0o600)
        with locked(_SESSIONS_PATH):
            existing_backend, _existing_account, session_id, tokens = _load_store()
            if existing_backend is not None and existing_backend != backend:
                # A different key's document. Keep the tokens (local), drop the session.
                session_id = None
            session_id, tokens = mutate(session_id, set(tokens))
            write_json_atomic(
                _SESSIONS_PATH,
                {
                    "version": STORE_VERSION,
                    "backend": backend,
                    "account_id": account,
                    "session": session_id,
                    "proxy_tokens": sorted(tokens),
                },
            )
        _STORE_ACCOUNT = account
        try:
            _SESSIONS_PATH.chmod(0o600)
        except OSError:
            pass
    except Exception as exc:
        log.warning("composio: could not persist session store: %s", exc)


def _persist_session_id(session_id: Optional[str]) -> None:
    def _mutate(_existing: Optional[str], tokens: set[str]):
        return session_id, tokens

    _write_store(_mutate)


def proxy_token() -> str:
    """The stable opaque MCP proxy token for this workspace, minting one if needed.

    Idempotent on purpose: the boot-time gateway install calls this on every restart, and
    churning the token would strand agents holding the previous URL.

    The token never leaves this pod: it is minted here and stored in the 0600
    ``sessions.json``, which is also the only thing that can resolve it. A store that is
    lost takes every agent's proxy URL with it, and the next sweep mints a fresh token and
    rewrites every agent's MCP config.
    """
    _ensure_sessions_loaded()
    for token in sorted(_PROXY_TOKENS):
        return token

    minted = secrets.token_urlsafe(32)
    chosen: list[str] = []

    def _mutate(session_id: Optional[str], tokens: set[str]):
        # Another process may have minted one between our read and this lock; prefer
        # whatever is already on disk so both agree.
        existing = sorted(tokens)
        if existing:
            chosen.append(existing[0])
            return session_id, tokens
        chosen.append(minted)
        tokens.add(minted)
        return session_id, tokens

    _write_store(_mutate)
    token = chosen[0] if chosen else minted
    _PROXY_TOKENS.add(token)
    return token


def account_for_proxy_token_local(token: str) -> Optional[str]:
    """Resolve a proxy token to this workspace's Composio account id. No network.

    No lock either. A miss re-reads the store once, unlocked: one read of an atomically
    replaced file is consistent on its own (see :func:`_load_store`), and the writer's
    flock can block for up to two seconds, which this path, called on every agent
    ``tools/call`` from the event loop, must never do.
    """
    if not token:
        return None
    _ensure_sessions_loaded()
    if token not in _PROXY_TOKENS:
        # A token written by another process since this one last read. Proxy tokens are
        # local secrets, adopted regardless of the backend stamp. Unlocked on purpose.
        try:
            _backend, _account, _session, tokens = _load_store()
        except Exception:
            return None
        _PROXY_TOKENS.update(tokens)
        if token not in _PROXY_TOKENS:
            return None
    return _STORE_ACCOUNT or byo_key.user_id()


async def account_for_proxy_token(token: str) -> Optional[str]:
    """Resolve an MCP proxy token to this workspace's Composio account id.

    **Purely local.** This pod's ``sessions.json`` is the only thing that knows a proxy
    token, so this runs on `initialize`, `tools/list` and every `tools/call` as a set
    lookup with no network. A token this pod cannot place is unknown, full stop: the proxy
    answers 401 and the agent re-reads the config the next sweep rewrites.

    Async because the MCP proxy awaits it and the lookup is on that hot path; nothing here
    blocks.
    """
    return account_for_proxy_token_local(token)


def _delete_remote_session(session_id: str) -> None:
    try:
        swarm_client.delete_session(session_id)
        log.info("composio: deleted session %s", session_id)
    except swarm_client.ComposioError as exc:
        log.warning(
            "composio: could not delete session %s (it may linger server-side): %s",
            session_id, exc,
        )


def drain_orphaned_sessions() -> int:
    """Delete sessions belonging to a store this pod would not adopt. Returns the count.

    Called from the boot sweep rather than from whoever first reads the store, because
    that reader is usually the MCP proxy and a network call there would sit on the agent
    hot path. Best-effort throughout: a session that cannot be deleted is dropped from
    the queue anyway, since retrying it forever would re-block every boot.
    """
    if not _ORPHANED_SESSION_IDS:
        return 0
    pending, _ORPHANED_SESSION_IDS[:] = list(_ORPHANED_SESSION_IDS), []
    for session_id in pending:
        _delete_remote_session(session_id)
    return len(pending)


def _disabled_tools_config() -> dict[str, dict[str, list[str]]]:
    from services.cowork_agent.connectors.composio import action_prefs as composio_action_prefs

    try:
        prefs = composio_action_prefs.load_prefs()
    except Exception as exc:
        log.warning("composio: could not read action prefs: %s", exc)
        prefs = {}
    return {
        toolkit_id: {
            "disable": sorted(
                slug
                for slug, enabled in prefs.get(toolkit_id, {}).items()
                if enabled is False
            )
        }
        for toolkit_id in TOOLKITS
    }


def max_accounts_per_toolkit() -> int:
    """How many connected accounts one toolkit may pin in a session.

    Composio rejects a session pinning more than this, and a session without
    multi-account mode accepts exactly one.
    """
    multi = multi_account_config()
    return int(multi["max_accounts_per_toolkit"]) if multi else 1


def prune_scope_to_live_accounts(user_id: str) -> bool:
    """Drop pinned accounts that no longer exist in Composio. Returns True if any went.

    Runs before every session create and update. Composio requires a pinned connected
    account to exist and be enabled, and **one stale id fails the entire session**, not
    just its toolkit. A connection deleted from another workspace cannot reach into this
    pod's store, so this is what makes that deletion self-heal here.
    """
    from services.cowork_agent.connectors.composio import space_scope

    try:
        rows = accounts.list_connections(user_id, statuses=["ACTIVE"])
    except Exception as exc:
        log.warning(
            "composio: could not list connections while pruning scope for user=%s: %s",
            user_id, exc,
        )
        return False
    live = {
        row.get("connected_account_id")
        for row in rows
        if row.get("connected_account_id") and not row.get("is_disabled")
    }
    return space_scope.prune_to(live)


def _session_config(user_id: str) -> dict[str, Any]:
    """The toolkits/tools/connected_accounts this workspace's session is built from."""
    from services.cowork_agent.connectors.composio import space_scope

    prune_scope_to_live_accounts(user_id)
    enabled = space_scope.enabled_toolkits()
    if not enabled:
        raise NoToolkitsEnabled(
            "No connectors are enabled in this workspace. Connections are shared across "
            "the account; enable the ones this workspace should use on the Connectors "
            "tab."
        )
    config: dict[str, Any] = {
        # Checked before Composio looks up a connection, so this is the outer boundary.
        "toolkits": {"enable": enabled},
        "tools": _disabled_tools_config(),
    }
    pinned = space_scope.pins()
    if pinned:
        # An exact override with no fallback: without it Composio resolves the most
        # recently connected account at execution time, so a connection made in another
        # workspace could silently repoint this one.
        config["connected_accounts"] = pinned
    multi = multi_account_config()
    if multi:
        config["multi_account"] = multi
    return config


def invalidate_session() -> None:
    global _SESSION_ID, _session_mcp_cache
    with _SESSION_LOCK:
        _ensure_sessions_loaded()
        session_id, _SESSION_ID = _SESSION_ID, None
        _session_mcp_cache = None
        _persist_session_id(None)
    if session_id:
        _delete_remote_session(session_id)


# xo-swarm-api exposes use()+update() as one call (PUT /sessions/{id}), not a separate
# cheap "just reuse, don't push config" primitive: every session read is now a network
# hop. This short-TTL cache is what keeps the MCP proxy hot path (build_mcp_server_entry
# runs on every agent tool call) from paying that hop on every single request; see
# DEVELOPING.md §10.3.
_SESSION_MCP_CACHE_TTL = float(os.getenv("COMPOSIO_SESSION_MCP_CACHE_TTL", "5"))
_session_mcp_cache: Optional[tuple[str, dict[str, Any], float]] = None  # (sid, session, expires_at)


def _cached_session() -> Optional[dict[str, Any]]:
    """The live session's cached response, or None once it is stale or superseded."""
    cached = _session_mcp_cache     # one read: another thread may rebind the global
    if cached and cached[0] == _SESSION_ID and cached[2] > time.monotonic():
        return cached[1]
    return None


def _update_payload(config: dict[str, Any]) -> dict[str, Any]:
    """``config`` (from :func:`_session_config`), shaped for an *update* rather than a
    create.

    ``session.update()`` is a patch (a field left out is left alone), so turning
    multi-account mode off, or clearing every pin, must be sent as an explicit
    empty/None rather than an absent key, or a session minted with either on would
    never converge after an operator turns it off. ``_session_config`` omits both keys
    when they're off/empty (correct for `.create()`, which should never send them at
    all in that case), so the two keys this call cares about are always forced present
    here instead of relying on it.
    """
    payload = dict(config)
    payload.setdefault("connected_accounts", {})
    payload.setdefault("multi_account", None)
    return payload


def sync_session(user_id: str) -> None:
    """Push this workspace's current scope onto its live session, if it has one."""
    global _session_mcp_cache
    if not user_id:
        return
    with _SESSION_LOCK:
        _ensure_sessions_loaded()
        sid = _SESSION_ID
        if not sid:
            return
        try:
            config = _session_config(user_id)
        except NoToolkitsEnabled:
            # Nothing left enabled here. Drop the session rather than leaving one behind
            # that still reaches whatever it was last configured with.
            invalidate_session()
            return
        try:
            session = swarm_client.update_session(sid, _update_payload(config))
            _session_mcp_cache = (sid, session, time.monotonic() + _SESSION_MCP_CACHE_TTL)
            log.info("composio: updated session %s", sid)
        except Exception as exc:
            log.warning(
                "composio: session update failed, falling back to re-mint: %s", exc,
            )
            invalidate_session()


def get_session(user_id: str) -> dict[str, Any]:
    """This workspace's Composio session, minting or refreshing one as needed.

    ``user_id`` is the bare account id: connections belong to the account, not to a
    workspace. What *this* workspace may reach comes from :func:`_session_config`.

    Returns the plain dict xo-swarm-api answers with (``{"session_id":, "mcp": {...}}``)
    rather than a live SDK object: :func:`build_mcp_server_entry`'s ``_attr()`` calls
    already handle either shape.

    Raises :class:`NoToolkitsEnabled` when the workspace has enabled nothing. Composio's
    behaviour for an empty ``toolkits`` allowlist is unspecified, and "everything" would
    be the catastrophic reading of it, so the session is never created in that state.
    """
    global _SESSION_ID, _session_mcp_cache
    byo_key.require()
    user_id = _require_user_id(user_id, "get_session")
    _ensure_sessions_loaded()

    # Checked before the lock as well as under it: a cached tool call must not queue
    # behind another caller's network round trip.
    cached = _cached_session()
    if cached is not None:
        return cached

    with _SESSION_LOCK:
        cached = _cached_session()
        if cached is not None:
            return cached
        sid = _SESSION_ID
        now = time.monotonic()

        config = _session_config(user_id)          # raises before any network call

        if sid:
            try:
                session = swarm_client.update_session(sid, _update_payload(config))
                _session_mcp_cache = (sid, session, now + _SESSION_MCP_CACHE_TTL)
                return session
            except swarm_client.ComposioError as exc:
                log.debug("composio: update_session(%s) failed: %s", sid, exc)
                _SESSION_ID = None
                _persist_session_id(None)
                # The session may well still exist (a timeout looks the same as a 404
                # here). Queue it for the sweep; deleting now would add a second
                # network wait to the agent's tool call.
                if sid not in _ORPHANED_SESSION_IDS:
                    _ORPHANED_SESSION_IDS.append(sid)

        session = swarm_client.create_session(config)
        new_id = session.get("session_id")
        if new_id:
            _SESSION_ID = str(new_id)
            _persist_session_id(str(new_id))
            _session_mcp_cache = (str(new_id), session, time.monotonic() + _SESSION_MCP_CACHE_TTL)
        return session


def build_mcp_server_entry(user_id: str) -> dict[str, Any]:
    session = get_session(user_id)
    url = _attr(session, "mcp", "url")
    headers = _attr(session, "mcp", "headers", default=None)
    if not url:
        # Without this the entry would carry the literal string "None", which is
        # truthy: it passes every downstream guard and fails much later as an
        # opaque connection error.
        raise RuntimeError(
            f"composio: session for user={user_id} exposed no MCP url."
        )
    entry: dict[str, Any] = {"type": "http", "url": str(url)}
    if headers:
        entry["headers"] = dict(headers)
    log.info("composio: session %s -> %s", _SESSION_ID or "?", url)
    return entry
