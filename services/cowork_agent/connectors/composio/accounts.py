"""The apps a person can connect and their accounts: connect, list, name and disconnect."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Optional

from services.cowork_agent.connectors.composio import client as swarm_client

log = logging.getLogger("services.cowork_agent.connectors.composio.service")


def _require_user_id(user_id: Optional[str], what: str) -> str:
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError(
            f"composio.{what}: a real user_id is required (got {user_id!r})."
        )
    return uid


@dataclass(frozen=True)
class ToolkitMeta:
    slug: str
    display_name: str
    schemes: tuple[str, ...]


TOOLKITS: dict[str, ToolkitMeta] = {
    "gmail":           ToolkitMeta("GMAIL",           "Gmail",            ("OAUTH2",)),
    "googlecalendar":  ToolkitMeta("GOOGLECALENDAR",  "Google Calendar",  ("OAUTH2",)),
    "notion":          ToolkitMeta("NOTION",          "Notion",           ("OAUTH2",)),
    "googlesheets":    ToolkitMeta("GOOGLESHEETS",    "Google Sheets",    ("OAUTH2",)),
    "googledocs":      ToolkitMeta("GOOGLEDOCS",      "Google Docs",      ("OAUTH2",)),
    "googleslides":    ToolkitMeta("GOOGLESLIDES",    "Google Slides",    ("OAUTH2",)),
    "googlemeet":      ToolkitMeta("GOOGLEMEET",      "Google Meet",      ("OAUTH2",)),
    "figma":           ToolkitMeta("FIGMA",           "Figma",            ("OAUTH2",)),
    "slack":           ToolkitMeta("SLACK",           "Slack",            ("OAUTH2",)),
    # A bot token from BotFather, pasted on Composio's hosted page: the swarm mints
    # the same kind of link it does for OAuth, so the UI flow is identical.
    "telegram":        ToolkitMeta("TELEGRAM",        "Telegram",         ("API_KEY",)),
}


def toolkit_meta(toolkit_id: str) -> ToolkitMeta:
    meta = TOOLKITS.get(toolkit_id.lower())
    if meta is None:
        raise ValueError(f"Unknown toolkit: {toolkit_id!r}. Known: {sorted(TOOLKITS)}")
    return meta


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if obj is None:
            return default
        if isinstance(obj, dict):
            if name in obj:
                obj = obj[name]
                continue
            return default
        if hasattr(obj, name):
            obj = getattr(obj, name)
            continue
        return default
    return obj


def _callback_url() -> str:
    """This deployment's public OAuth callback. Required; there is no default.

    Fails closed on purpose. A wrong-origin callback is accepted by /connect and
    only breaks later, inside the popup, when the provider refuses the redirect,
    so guessing loopback here buys a 200 that lies. Read per call, so a test or a
    reload sees the current value.
    """
    url = os.getenv("COMPOSIO_CALLBACK_URL", "").strip()
    if not url:
        raise RuntimeError(
            "COMPOSIO_CALLBACK_URL is not set. Set it to this deployment's public "
            "callback URL (e.g. https://<origin>/api/connectors/composio/callback) "
            "and register that origin as an allowed callback on the Composio auth "
            "configs in the dashboard."
        )
    return url


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


# Composio rejects a max outside this range; clamped so an operator typo cannot 400
# every session creation.
MULTI_ACCOUNT_MIN_MAX = 2
MULTI_ACCOUNT_MAX_MAX = 10
MULTI_ACCOUNT_DEFAULT_MAX = 5

ALIAS_MAX_LENGTH = 128


def multi_account_config() -> Optional[dict[str, Any]]:
    """The session `multi_account` block, or None when the feature is off.

    Off is the Composio default: one account per toolkit per session, the most
    recently connected one. Turning it on lets an account hold several accounts
    for the same toolkit (work and personal Gmail) inside one session.
    """
    if not _env_flag("COMPOSIO_MULTI_ACCOUNT"):
        return None
    raw = os.getenv("COMPOSIO_MULTI_ACCOUNT_MAX", "").strip()
    try:
        max_accounts = int(raw) if raw else MULTI_ACCOUNT_DEFAULT_MAX
    except ValueError:
        log.warning(
            "composio: COMPOSIO_MULTI_ACCOUNT_MAX=%r is not an integer; using %d.",
            raw, MULTI_ACCOUNT_DEFAULT_MAX,
        )
        max_accounts = MULTI_ACCOUNT_DEFAULT_MAX
    clamped = max(MULTI_ACCOUNT_MIN_MAX, min(MULTI_ACCOUNT_MAX_MAX, max_accounts))
    if clamped != max_accounts:
        log.warning(
            "composio: COMPOSIO_MULTI_ACCOUNT_MAX=%d is outside %d-%d; using %d.",
            max_accounts, MULTI_ACCOUNT_MIN_MAX, MULTI_ACCOUNT_MAX_MAX, clamped,
        )
    return {
        "enable": True,
        "max_accounts_per_toolkit": clamped,
        # When true, an agent must name an account via the tool call's `account`
        # parameter instead of silently getting the most recent.
        "require_explicit_selection": _env_flag(
            "COMPOSIO_MULTI_ACCOUNT_REQUIRE_SELECTION"
        ),
    }


def multi_account_enabled() -> bool:
    return multi_account_config() is not None


def normalize_alias(alias: Optional[str]) -> Optional[str]:
    """Fold an alias to its stored form: trimmed, or None to mean "cleared"."""
    text = (alias or "").strip()
    if not text:
        return None
    if len(text) > ALIAS_MAX_LENGTH:
        raise ValueError(
            f"Alias is too long ({len(text)} chars); the limit is {ALIAS_MAX_LENGTH}."
        )
    return text


class AliasInUseError(ValueError):
    """An alias is already taken by another account of the same toolkit."""


def assert_alias_free(
    user_id: str,
    toolkit_id: str,
    alias: str,
    *,
    except_account_id: Optional[str] = None,
) -> None:
    """Composio requires an alias to be unique per user and toolkit.

    Checked here so a collision is a 409 naming the account that holds the
    alias, rather than an opaque SDK error surfaced as a 502.
    """
    slug = toolkit_meta(toolkit_id).slug
    folded = alias.casefold()
    for row in list_connections(user_id, toolkit_slugs=[slug]):
        if row.get("connected_account_id") == except_account_id:
            continue
        existing = (row.get("alias") or "").strip()
        if existing and existing.casefold() == folded:
            raise AliasInUseError(
                f"Alias {alias!r} is already used by connected account "
                f"{row.get('connected_account_id')} on {slug}."
            )


def initiate_connection(
    user_id: str,
    toolkit_id: str,
    auth_scheme: str = "OAUTH2",
    redirect_uri: Optional[str] = None,
    alias: Optional[str] = None,
    allow_multiple: bool = False,
) -> dict[str, Any]:
    # A new toolkit or scheme needs a row here (`meta.schemes`) and a matching
    # `TOOLKIT_AUTH_SCHEMES` row in xo-swarm-api's `utils/composio_client.py`; the
    # swarm's hosted link serves OAuth and key-based schemes alike.
    meta = toolkit_meta(toolkit_id)
    scheme = auth_scheme.upper()
    if scheme not in meta.schemes:
        raise ValueError(
            f"Toolkit {meta.slug} does not support auth scheme {scheme!r}. "
            f"Supported: {meta.schemes}"
        )
    callback = redirect_uri or _callback_url()
    alias = normalize_alias(alias)
    if alias:
        assert_alias_free(user_id, toolkit_id, alias)

    # user_id is never sent: xo-swarm-api resolves it from this backend's own bearer
    # token and only ever acts as the caller, never as a user_id it was handed.
    request = swarm_client.connect(
        toolkit_id,
        auth_scheme=scheme,
        redirect_uri=callback,
        alias=alias,
        allow_multiple=allow_multiple,
    )
    return {
        "auth_url": request.get("auth_url"),
        "connection_request_id": request.get("connection_request_id"),
        "alias": alias,
    }


def check_connection(connection_request_id: str) -> dict[str, Any]:
    # xo-swarm-api's own /connection-requests/{id} route already degrades an internal
    # Composio failure to this same FAILED shape; only a swarm-unavailable failure
    # (COMPOSIO_API_KEY missing, network down) propagates uncaught here, same as before.
    return swarm_client.connection_status(connection_request_id)


def list_connections(
    user_id: str,
    *,
    statuses: Optional[list[str]] = None,
    toolkit_slugs: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    # `user_ids=[user_id]` scoping now happens on xo-swarm-api, resolved from this
    # backend's own bearer token: the entire point of the migration. The response is
    # already shaped exactly like the `out` list this function used to build itself.
    try:
        return swarm_client.list_connections(statuses=statuses, toolkit_slugs=toolkit_slugs)
    except swarm_client.ComposioError as exc:
        if exc.authoritative:
            raise
        log.warning("composio: list_connections failed for user=%s: %s", user_id, exc)
        return []


def newest_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort connection rows newest-first, tolerating a missing created_at.

    Composio's ISO-8601 timestamps sort lexicographically, so no parsing is
    needed; a row with no timestamp sorts last rather than crashing the sort.
    """
    return sorted(rows, key=lambda r: str(r.get("created_at") or ""), reverse=True)


def list_toolkit_accounts(user_id: str, toolkit_id: str) -> list[dict[str, Any]]:
    """Every connected account this XO account holds for one toolkit.

    Newest first, which is also the order Composio resolves "the default
    account" in when a tool call names none.
    """
    meta = toolkit_meta(toolkit_id)
    rows = [
        row
        for row in list_connections(user_id, toolkit_slugs=[meta.slug])
        # Belt and braces: an SDK that ignored the server-side slug filter would
        # otherwise leak other toolkits' accounts into this list.
        if (row.get("toolkit") or "").upper() == meta.slug
    ]
    return newest_first(rows)


def set_alias(connected_account_id: str, alias: Optional[str]) -> Optional[str]:
    """Set or clear one connected account's alias.

    Returns the stored alias (None when cleared). Raises RuntimeError on an SDK
    failure: unlike the read paths, a silent no-op here would leave the caller
    believing a rename happened.
    """
    normalized = normalize_alias(alias)
    try:
        swarm_client.set_alias(connected_account_id, normalized)
    except swarm_client.ComposioError as exc:
        # No special-casing of "not owned" (a 404 from xo-swarm-api) here on purpose:
        # the router has never distinguished it from any other alias-update failure,
        # so both keep mapping to the same 502.
        log.warning(
            "composio: set_alias failed for account=%s: %s", connected_account_id, exc,
        )
        raise RuntimeError(f"Composio rejected the alias update: {exc}") from exc
    return normalized


def disconnect(connected_account_id: str) -> bool:
    """Delete a connected account. Raises ValueError if it is not this user's: that
    ownership check now lives on xo-swarm-api, the only thing that can tell "not
    yours" apart from "already gone". Any other failure still degrades to False.
    """
    try:
        swarm_client.disconnect(connected_account_id)
        return True
    except swarm_client.ComposioNotFound as exc:
        raise ValueError(str(exc)) from exc
    except swarm_client.ComposioError as exc:
        log.warning("composio: disconnect failed: %s", exc)
        return False


def list_tools(
    user_id: str,
    toolkit_id: str,
    *,
    include_disabled: bool = False,
) -> list[dict[str, Any]]:
    meta = toolkit_meta(toolkit_id)
    try:
        tools = swarm_client.list_tools(toolkit_id)
    except swarm_client.ComposioError as exc:
        if exc.authoritative:
            raise
        log.warning("composio: list_tools failed (toolkit=%s): %s", meta.slug, exc)
        return []

    from services.cowork_agent.connectors.composio import action_prefs as composio_action_prefs
    from services.cowork_agent.connectors.composio import categories as composio_categories

    # Read the prefs ONCE, not per slug inside the loop: that is up to 200 reads of the
    # whole store per request.
    disabled = composio_action_prefs.disabled_slugs(toolkit_id)

    out: list[dict[str, Any]] = []
    for t in tools:
        slug = t.get("slug", "") or t.get("name", "")
        enabled = slug not in disabled
        if not include_disabled and not enabled:
            continue
        entry: dict[str, Any] = {
            "slug": slug,
            "name": t.get("name", ""),
            "description": t.get("description", ""),
            "parameters": t.get("parameters", {}),
            "enabled": enabled,
        }
        category = composio_categories.classify(toolkit_id, slug)
        if category is not None:
            entry["category"] = category
        out.append(entry)
    return out
