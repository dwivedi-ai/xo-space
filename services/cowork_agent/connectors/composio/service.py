"""Connected apps through Composio, in one place for the rest of XO.

Passes names on: the accounts are in ``accounts.py``, the session in ``sessions.py``, the gateways in
``gateways.py``.
"""

from __future__ import annotations

import logging

from services.cowork_agent.connectors.composio import accounts
from services.cowork_agent.connectors.composio import byo_key  # noqa: F401
from services.cowork_agent.connectors.composio import client as swarm_client  # noqa: F401
from services.cowork_agent.connectors.composio import gateways
from services.cowork_agent.connectors.composio import paths  # noqa: F401
from services.cowork_agent.connectors.composio import sessions
from utils.passed_on import pass_on

from services.cowork_agent.connectors.composio.accounts import (  # noqa: F401
    ALIAS_MAX_LENGTH, MULTI_ACCOUNT_DEFAULT_MAX, MULTI_ACCOUNT_MAX_MAX, MULTI_ACCOUNT_MIN_MAX, TOOLKITS,
    AliasInUseError, ToolkitMeta, assert_alias_free, _attr, _callback_url, _env_flag, list_toolkit_accounts,
    list_tools, multi_account_config, multi_account_enabled, newest_first, normalize_alias, _require_user_id,
    toolkit_meta,
)
from services.cowork_agent.connectors.composio.gateways import (  # noqa: F401
    _DEFAULT_RECONCILE_INTERVAL, _KICK_MIN_INTERVAL, _LAST_ERRORS, _RETRY_DELAYS, GatewaySweep,
    gateway_reconcile_loop, _log_sweep_task_outcome, reconcile_interval, _report, _sweep_lock,
)
from services.cowork_agent.connectors.composio.sessions import (  # noqa: F401
    _ORPHANED_SESSION_IDS, _PROXY_TOKENS, _SESSION_LOCK, _SESSION_MCP_CACHE_TTL, STORE_VERSION,
    NoToolkitsEnabled, account_for_proxy_token, account_for_proxy_token_local, _backend_stamp,
    _cached_session, _delete_remote_session, _disabled_tools_config, drain_orphaned_sessions,
    _ensure_sessions_loaded, get_session, _load_store, max_accounts_per_toolkit,
    _persist_session_id, prune_scope_to_live_accounts, _session_config, _update_payload, _write_store,
)

#: Names that are set as well as read. They live in the file that owns them, and reading or setting one here
#: reads or sets it there.
pass_on(__name__, {
    accounts: ("check_connection", "disconnect", "initiate_connection", "list_connections", "set_alias"),
    gateways: ("_LAST_SWEEP_AT", "_SWEEP_LOCK", "_SWEEP_TASK", "_apply_to_agents", "_composio_proxy_url",
               "_sleep", "gateway_install_agents", "install_gateways", "install_into_gateway",
               "kick_gateway_sweep"),
    sessions: ("_LEGACY_SESSIONS_PATHS", "_SESSIONS_LOADED", "_SESSIONS_PATH", "_SESSION_ID",
               "_STORE_ACCOUNT", "_session_mcp_cache", "build_mcp_server_entry",
               "invalidate_session", "proxy_token", "sync_session"),
})

log = logging.getLogger(__name__)
