"""Build API and conversation tool rows from the same model catalog."""

from __future__ import annotations

import dataclasses
from typing import Any

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.engine.catalog import Catalog

#: The models feature's behaviour of a runtime whose default is the model it ran last.
LAST_USED = "default_is_last_used"


def last_used(runtime: c.Runtime | None) -> bool:
    chosen = runtime.features().features.get("models") if runtime is not None else None
    return getattr(chosen, "behaviour", None) == LAST_USED


def runtime_rows(catalog: Catalog) -> list[dict[str, Any]]:
    """Keep aliases on their model row and flag the offered representatives."""
    offered = {m.id for m in catalog.offered()}
    return [{**dataclasses.asdict(m), "offered": m.id in offered} for m in catalog.models]


def agent_rows(catalog: Catalog) -> list[dict[str, Any]]:
    """The models an agent chooses from (``Catalog.offered``), each with the efforts it takes."""
    rows = []
    for m in catalog.offered():
        efforts = m.effort_options if m.takes_effort else ()
        rows.append({"id": m.id, "name": m.name, "description": m.description, "is_default": m.is_default,
                     "default_effort": m.default_effort if m.takes_effort else None,
                     "efforts": [dataclasses.asdict(o) for o in efforts]})
    return rows
