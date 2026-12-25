"""
Hermes on-disk layout, sourced from the hermes manifest (``get_agent("hermes")``).

Anchored to the hermes manifest **specifically** (not the active agent): every
consumer is hermes-specific and must always see hermes paths regardless of
``AGENT_NAME``.
"""
from __future__ import annotations

from services.cowork_agent.registry.agent_registry import get_agent

_HERMES = get_agent("hermes")

# ── On-disk layout ───────────────────────────────────────────────────────────

HERMES_DIR = _HERMES.home_dir
HERMES_PROFILES_DIR = _HERMES.agents_dir
HERMES_CONFIG_FILE = _HERMES.config_file
