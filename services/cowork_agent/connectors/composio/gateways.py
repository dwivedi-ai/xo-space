"""Puts Composio into the agents' gateways, and keeps it there."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from services.cowork_agent.connectors.composio import byo_key
from services.cowork_agent.connectors.composio import sessions
from services.cowork_agent.connectors.composio.sessions import (
    drain_orphaned_sessions, _ensure_sessions_loaded,
)

log = logging.getLogger("services.cowork_agent.connectors.composio.service")


def _composio_proxy_url() -> str:
    port = int(os.getenv("PORT", "5002"))
    return f"http://127.0.0.1:{port}/mcp/composio-proxy/u/{sessions.proxy_token()}"


def install_into_gateway(
    agent: str, *, proxy_url: Optional[str] = None,
) -> dict[str, Any]:
    """Point one agent's config at this workspace's proxy.

    Synchronous, and it may block: minting the proxy URL reads and may rewrite this pod's
    token store. The reconcile sweep therefore mints once and passes ``proxy_url`` in,
    rather than paying that per agent.

    Takes no identity: the proxy URL carries an opaque token that only this pod can
    resolve, and the account behind it is whatever ``sessions.json`` is stamped with.
    """
    from services.cowork_agent.connectors.composio import mcp

    target = mcp.load_target(agent)
    if target is None:
        return {
            "ok": False,
            "error": (
                f"Agent '{agent}' does not support gateway MCP install "
                f"(no enabled 'mcp' block in config/agents/{agent}/manifest.json)."
            ),
        }
    if proxy_url is None:
        try:
            proxy_url = _composio_proxy_url()
        except Exception as exc:
            log.warning("composio: gateway install could not build proxy URL: %s", exc)
            return {"ok": False, "error": str(exc)}
    return mcp.apply(target, proxy_url)


def gateway_install_agents() -> list[str]:
    from services.cowork_agent.connectors.composio import mcp

    return mcp.agents_with_targets()


# ── The reconcile sweep ─────────────────────────────────────────────────────
#
# Installing the MCP gateway into agents is automatic and has no manual path. The sweep
# is idempotent and runs at boot with backoff, on a timer, and when the Connectors tab
# loads, which between them close every case a one-shot boot install would miss: XO
# unreachable at boot, an agent config that did not exist yet, an agent that rewrote its
# config and dropped the entry, a token the swarm never recorded.

@dataclass(frozen=True)
class GatewaySweep:
    """The outcome of one :func:`install_gateways` pass."""

    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    # None when the sweep ran; otherwise which gate stopped it: "no_agents",
    # "no_credential", "no_space" or "account_unavailable".
    skipped: Optional[str] = None
    # Whether waiting can help. Only an unreachable swarm changes on its own: the XO
    # credential is fixed at boot and the workspace id is injected by the pod.
    retryable: bool = False
    # One sentence for the console, where the boot summary is the only thing read.
    detail: str = ""

    @property
    def ran(self) -> bool:
        return self.skipped is None


_SWEEP_LOCK: Optional[asyncio.Lock] = None
_SWEEP_TASK: Optional["asyncio.Task[GatewaySweep]"] = None
_LAST_SWEEP_AT = 0.0                     # monotonic; 0 = never
_LAST_ERRORS: dict[str, str] = {}        # agent -> last printed error, so sweeps stay quiet
_RETRY_DELAYS: tuple[int, ...] = (5, 15, 30, 60, 120, 300)   # while XO is unreachable
_KICK_MIN_INTERVAL = 30.0                # seconds between sweeps a page load may start
_DEFAULT_RECONCILE_INTERVAL = 600.0
_sleep = asyncio.sleep                   # module attribute so tests can shorten the loop


def _sweep_lock() -> asyncio.Lock:
    # Created lazily so importing this module does not require a running loop.
    global _SWEEP_LOCK
    if _SWEEP_LOCK is None:
        _SWEEP_LOCK = asyncio.Lock()
    return _SWEEP_LOCK


def reconcile_interval() -> float:
    """Seconds between periodic sweeps: ``COMPOSIO_MCP_RECONCILE_INTERVAL``, default 600.

    ``0`` (or a negative number) disables the periodic pass: the boot sweep, its
    retries and the Connectors-tab kick still run.
    """
    raw = (os.getenv("COMPOSIO_MCP_RECONCILE_INTERVAL") or "").strip()
    if not raw:
        return _DEFAULT_RECONCILE_INTERVAL
    try:
        return float(raw)
    except ValueError:
        log.warning(
            "composio: COMPOSIO_MCP_RECONCILE_INTERVAL=%r is not a number; using %s.",
            raw, _DEFAULT_RECONCILE_INTERVAL,
        )
        return _DEFAULT_RECONCILE_INTERVAL


def _report(agent: str, result: dict[str, Any], announce: bool) -> None:
    # print, not log.info: `services.*` loggers are not wired to a handler, and the boot
    # summary is the only place anyone looks. Later sweeps print only what changed.
    if result.get("ok"):
        _LAST_ERRORS.pop(agent, None)
        if result.get("changed") is False:
            if announce:
                print(f"   Composio MCP: {agent} already current ({result.get('config_path')})")
        else:
            print(f"✅ Composio MCP installed for {agent}: {result.get('config_path')}")
        return
    error = str(result.get("error") or "")
    if announce or _LAST_ERRORS.get(agent) != error:
        # Expected when an agent isn't provisioned on this host: its config file
        # simply doesn't exist yet. A later sweep installs once it appears.
        print(f"⚠️ Composio MCP skipped for {agent}: {error}")
    _LAST_ERRORS[agent] = error


def _apply_to_agents(agents: list[str], announce: bool) -> dict[str, dict[str, Any]]:
    """The blocking half of a sweep, run off the event loop.

    Mints the proxy URL once (that is one read of this pod's token store), then writes
    every agent. Also drains any sessions left behind by a store this pod would not
    adopt; this is the one place a network call for that is safe to make.
    """
    try:
        drain_orphaned_sessions()
    except Exception as exc:
        log.warning("composio: could not drain orphaned sessions: %s", exc)

    try:
        proxy_url = _composio_proxy_url()
    except Exception as exc:
        log.warning("composio: gateway install could not build proxy URL: %s", exc)
        results = {agent: {"ok": False, "error": str(exc)} for agent in agents}
        for agent, result in results.items():
            _report(agent, result, announce)
        return results

    results: dict[str, dict[str, Any]] = {}
    for agent in agents:
        try:
            result = install_into_gateway(agent, proxy_url=proxy_url)
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        results[agent] = result
        _report(agent, result, announce)
    return results


async def install_gateways(*, announce: bool = True) -> GatewaySweep:
    """One idempotent sweep: point every agent whose manifest declares an enabled
    ``mcp`` block at this workspace's Composio proxy.

    Identity: ``install_into_gateway`` wants this account's Composio user id, and there
    is no request to carry one. The backend holds its own XO credential, so it asks
    xo-swarm-api directly: the same fetch every later request reads from cache, so
    this also warms it.

    Fail closed and quietly: no credential, no space identity, or an unreachable
    swarm means nothing is installed and the agents keep whatever config they already
    have. The returned :class:`GatewaySweep` says which gate closed and whether a
    later sweep can pass it. Never raises; nothing here is fatal to boot.

    Single-flight: the boot loop and a Connectors-tab kick share one lock, so two
    sweeps never interleave their writes. The file and network work runs in a worker
    thread (minting the token is a blocking HTTP call), so a slow swarm does not
    stall the event loop.

    ``announce`` prints the full per-agent summary (the boot pass). Later sweeps print
    only what changed and errors not seen before.
    """
    global _LAST_SWEEP_AT

    async with _sweep_lock():
        try:
            agents = gateway_install_agents()
            if not agents:
                detail = "no agent manifest declares an enabled 'mcp' block"
                log.info("composio: %s; nothing to install.", detail)
                return GatewaySweep(skipped="no_agents", detail=detail)

            if not byo_key.configured():
                detail = "no Composio API key is configured"
                log.info(
                    "composio: %s; skipping MCP install for %s. Add a key to activate "
                    "connectors.", detail, agents,
                )
                return GatewaySweep(skipped="no_key", detail=detail)

            _ensure_sessions_loaded()

            results = await asyncio.to_thread(_apply_to_agents, agents, announce)
            return GatewaySweep(results=results)
        finally:
            _LAST_SWEEP_AT = time.monotonic()


async def gateway_reconcile_loop() -> None:
    """The lifespan task: sweep now, retry while XO is unreachable, then keep every
    agent's config current on a timer. Cancelled at shutdown.

    Backoff follows ``_RETRY_DELAYS`` and stays at its last value; a gate that cannot
    open without a restart ends the loop after one console line. After a sweep runs,
    the next one is :func:`reconcile_interval` seconds later; ``0`` stops here.
    """
    attempt = 0
    announce = True
    while True:
        try:
            sweep = await install_gateways(announce=announce)
        except Exception as exc:  # a bug must not kill the timer; the next tick retries
            log.exception("composio: gateway sweep failed unexpectedly: %s", exc)
            sweep = GatewaySweep(skipped="account_unavailable", retryable=True, detail=str(exc))
        announce = False

        if sweep.skipped and not sweep.retryable:
            print(f"⚠️ Composio MCP: not installed: {sweep.detail}. Fix it and restart xo-space.")
            return

        if sweep.skipped:
            delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
            if attempt < len(_RETRY_DELAYS):
                print(f"   Composio MCP: {sweep.detail}; retrying in {delay}s")
            attempt += 1
        else:
            attempt = 0
            delay = reconcile_interval()
            if delay <= 0:
                return
        await _sleep(delay)


def _log_sweep_task_outcome(task: "asyncio.Task[GatewaySweep]") -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("composio: background gateway sweep failed: %s", exc)


def kick_gateway_sweep() -> bool:
    """Start a background sweep from a request handler: fire and forget.

    Called where the Reinstall button used to be pressed: when the Connectors tab
    loads or its Refresh is pressed. Single-flight and rate-limited, so a page that
    reloads in a loop costs nothing; the handler never waits on it. Returns whether a
    sweep was scheduled.
    """
    global _SWEEP_TASK
    if _SWEEP_TASK is not None and not _SWEEP_TASK.done():
        return False
    if _SWEEP_LOCK is not None and _SWEEP_LOCK.locked():
        return False
    if _LAST_SWEEP_AT and time.monotonic() - _LAST_SWEEP_AT < _KICK_MIN_INTERVAL:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    _SWEEP_TASK = loop.create_task(install_gateways(announce=False))
    _SWEEP_TASK.add_done_callback(_log_sweep_task_outcome)
    return True
