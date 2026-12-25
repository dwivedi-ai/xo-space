"""A runtime's models read through the catalog store and laid out one row per
model, for the tests of each runtime's model list."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.registry.agent_registry import get_agent
from services.cowork_agent.storm.engine.catalog import Catalog, Catalogs

log = logging.getLogger(__name__)


def http_rows(catalog: Catalog) -> list[dict[str, Any]]:
    """One row per model, its id under the manifest's ``model_prefix``."""
    manifest = get_agent(catalog.agent)
    offered = {m.id for m in catalog.offered()}
    return [{
        "id": f"{manifest.model_prefix}/{m.id}",
        "name": m.name or m.id,
        "provider_id": catalog.agent,
        "capabilities": dict(manifest.model_capabilities),
        "pricing": {"prompt": 0, "completion": 0},
        "metadata": {"model": m.id, "efforts": list(m.efforts),
                     "effort_options": [dataclasses.asdict(o) for o in m.effort_options],
                     "offered": m.id in offered, "default": m.is_default,
                     **({"via": m.source, "local": True} if m.source else {})},
    } for m in catalog.models]


def http_models(agent: str, runtime: c.Runtime, catalogs: Catalogs) -> list[dict[str, Any]]:
    """The rows, read on this thread's own event loop; none when the runtime can't say."""
    try:
        catalog = asyncio.run(catalogs.read(runtime, agent))
    except c.RuntimeFailure as exc:
        log.warning("%s models: %s (%s)", agent, exc.message, exc.code)
        return []
    return http_rows(catalog)
