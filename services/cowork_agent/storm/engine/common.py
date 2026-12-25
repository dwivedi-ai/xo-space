"""Small helpers that several parts of the engine use."""

from __future__ import annotations

import logging
from typing import Any, Callable

from app.db.repositories import sessions as sessions_db
from services.cowork_agent.storm.engine.ports import Writes

log = logging.getLogger(__name__)

#: The hex digits of a new id (``cse_…``, ``grant_…``).
ID_HEX = 16


def _try(w: Writes, name: str, fn: Callable[[], Any]) -> None:
    """Run a collaborator's part of a transaction under a savepoint: if it
    fails, only its own writes are undone, and the rest of the change
    commits."""
    w.execute(f"SAVEPOINT {name}")
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - its failure is logged; the engine's own change stands
        w.execute(f"ROLLBACK TO {name}")
        log.warning("storm: the review queue could not %s: %s", name, getattr(exc, "message", exc))
    finally:
        w.execute(f"RELEASE {name}")


def _epoch_of(w: Writes, session_id: str) -> int:
    return sessions_db.epoch_of(w, session_id)
