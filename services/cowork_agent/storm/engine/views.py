"""What the engine shows: sessions as views, and its status at a glance.

Part of ``Engine`` (``engine.engine``), which holds the state and starts everything.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import deque
from typing import Any, Iterable, Mapping

from app.db.repositories import sessions as sessions_db, turns as turns_db
from services.cowork_agent.storm.engine.admission import Wait
from services.cowork_agent.storm.engine.model import PRIORITY_RANK, ROLES, STATUSES, SessionNotFound, SessionRefused
from services.cowork_agent.storm.engine.session import native
from services.cowork_agent.storm.engine.turn_input import _decision_wait

#: The session states in which its agent is running (xo-coworker reads "Working" from ``busy`` only).
#: ``queued`` isn't one: a gate holds it back with no process, and its view's ``waiting`` says why.
BUSY_STATES = frozenset({"starting", "running", "stopping"})

#: Where a view row (``sessions_db.SESSION_COLUMNS``) has the session's status.
_STATUS = 10


def _summary(samples: deque[float]) -> dict[str, Any]:
    if not samples:
        return {"count": 0, "p50": None, "p95": None}
    ordered = sorted(samples)
    return {"count": len(ordered), "p50": round(statistics.median(ordered)),
            "p95": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))])}


class Views:
    """Sessions and the engine's state, as the routes show them."""

    async def health(self, agent: str):
        """``agent``'s health (``storm.health``): its runtime, login and
        usage limits now."""
        from services.cowork_agent.storm import health
        return await health.check(agent, self._runtimes(agent), self.pool)

    async def list_sessions(self, *, chat: str | None = None, thread: str | None = None, role: str | None = None,
                            state: str | None = None, after_seq: int = 0, before_seq: int | None = None,
                            limit: int = 100) -> list[dict[str, Any]]:
        """Paged by seq, oldest first: the ``limit`` after ``after_seq``, or,
        with ``before_seq`` alone, the ``limit`` right before it."""
        if state is not None and state not in STATUSES:
            raise SessionRefused("bad_filter", f"state is one of {', '.join(STATUSES)}, not {state!r}.")
        if role is not None and role not in ROLES:
            raise SessionRefused("bad_filter", f"role is one of {', '.join(sorted(ROLES))}, not {role!r}.")
        backwards = before_seq is not None and after_seq == 0
        rows = await self.store.read(lambda conn: sessions_db.list_session_rows(
            conn, chat=chat, thread=thread, role=role, state=state, after_seq=after_seq, before_seq=before_seq,
            limit=limit, backwards=backwards))
        holds = await self._holds(r[0] for r in rows)
        said = await self._said_waits(rows)
        return [self._view(r, holds.get(r[0]), said) for r in (reversed(rows) if backwards else rows)]

    async def get_sessions(self, session_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """The views of these sessions, by id (unknown ids are left out)."""
        ids = list(dict.fromkeys(session_ids))
        if not ids:
            return {}
        found = await self.store.read(lambda conn: sessions_db.session_rows(conn, ids))
        holds = await self._holds(ids)
        said = await self._said_waits(found)
        return {row[0]: self._view(row, holds.get(row[0]), said) for row in found}

    async def get_session(self, session_id: str) -> dict[str, Any]:
        row = await self.store.read(lambda conn: sessions_db.session_row(conn, session_id))
        if row is None:
            raise SessionNotFound(session_id)
        return self._view(row, (await self._holds([session_id])).get(session_id), await self._said_waits([row]))

    async def _said_waits(self, rows: Iterable[tuple]) -> dict[str, Wait]:
        """For each ``queued`` session of these view rows that this engine
        hasn't held back itself since it started (a restart forgets
        ``_queued``), the wait its last ``queued`` ``session`` event says."""
        ids = [r[0] for r in rows if r[_STATUS] == "queued" and r[0] not in self._queued]
        if not ids:
            return {}

        def read(conn) -> dict[str, Wait]:
            out: dict[str, Wait] = {}
            for session_id in ids:
                row = turns_db.last_queued_event(conn, session_id)
                wait = Wait.from_event(json.loads(row[0])) if row else None
                if wait is not None:
                    out[session_id] = wait
            return out
        return await self.store.read(read)

    def _waiting(self, session_id: str, status: str, said: Mapping[str, Wait] | None) -> dict[str, Any] | None:
        """The view's ``waiting``: what a ``queued`` session waits for, as
        this engine held it back, else as its last ``queued`` event says;
        None for any other state."""
        if status != "queued":
            return None
        wait = self._queued.get(session_id) or (said or {}).get(session_id)
        return wait.as_dict() if wait is not None else None

    async def status(self) -> dict[str, Any]:
        """The engine at a glance (ch 07 §11; ch 17 §2.7)."""
        def read(conn) -> dict[str, Any]:
            return {
                "by_state": dict(sessions_db.session_counts_by_status(conn)),
                "released": sessions_db.count_released(conn),
                "queue": sessions_db.queue_counts(conn),
                "review_open": sessions_db.open_review_counts(conn),
            }
        data = await self.store.read(read)
        holds = await self.store.read(self._read_holds())
        by_priority = {p: 0 for p in PRIORITY_RANK}
        by_pool: dict[str, int] = {}
        for pool, priority, count in data["queue"]:
            by_priority[priority] += count
            by_pool[pool] = by_pool.get(pool, 0) + count
        lives = list(self._live.values())
        return {
            "sessions": {"by_state": data["by_state"], "live": len(lives),
                         "warm": sum(1 for live in lives if live.idle), "released": data["released"],
                         "parked": data["by_state"].get("parked", 0), "held_back": sorted(self._survivors),
                         "paused": dict(self._paused), "store_failed": sorted(self._store_failed),
                         "backing_off": {s: {"why": b.why, "failed_starts": b.failed_starts,
                                             "until_next_message": b.not_before == math.inf}
                                         for s, b in self._backoff.items()},
                         "waiting_for_decision": {s: {"items": items, "why": _decision_wait(items)}
                                                  for s, (items, _expires) in holds.items()}},
            "queue": {"by_priority": by_priority, "by_pool": by_pool,
                      "waiting": {sid: wait.reason for sid, wait in self._queued.items()}},
            "pools": [p.as_dict() for p in sorted(self._pools.values(), key=lambda p: p.id)],
            "review": {"open": data["review_open"][0], "parked": data["review_open"][1]},
            "latency_ms": {"wake_to_start": _summary(self._wake_to_start),
                           "start_to_first_token": _summary(self._first_token)},
        }

    def _view(self, row: tuple, decision_items: list[str] | None = None,
              said: Mapping[str, Wait] | None = None) -> dict[str, Any]:
        (session_id, seq, chat_id, thread_ts, role, preset, agent, pool, spec, native_id, status, epoch, recycle,
         paused, retired_at, created_at, updated_at) = row
        spec = json.loads(spec)
        live = self._live.get(session_id)
        turn = live.facts.turn if live else None
        runtime = self._runtimes(agent)
        running = live.session.running() if live and live.session else None
        return {
            "id": session_id, "seq": seq, "chat_id": chat_id, "thread_ts": thread_ts, "role": role,
            "preset": preset, "agent": agent, "pool": pool, "model": spec.get("model"), "effort": spec.get("effort"),
            "effort_label": self.catalogs.label(agent, spec.get("model"), spec.get("effort")),
            "permission_mode": (spec.get("permissions") or {}).get("mode"), "cwd": spec.get("cwd"),
            "native_id": native_id, "state": status, "epoch": epoch, "recycle_pending": bool(recycle),
            "paused": paused, "retired_at": retired_at, "created_at": created_at, "updated_at": updated_at,
            "running": {"model": running[0], "effort": running[1], "effort_label": self.catalogs.label(agent, *running)}
            if running else None,
            "current_turn": {"id": turn.id, "origin": turn.origin} if turn else None,
            "live_runs": len(live.facts.runs) if live else 0,
            # An agent is running: a turn or its start or stop, or a sub-agent working on after its turn ended.
            # A queued session runs nothing: it says what it waits for instead (``waiting``).
            "busy": status in BUSY_STATES or bool(live and live.background_runs()),
            "waiting": self._waiting(session_id, status, said),
            "held": len(live.facts.held) if live else 0,
            "held_items": live.held_items() if live else [],
            # Parked items it waits on: its queued work runs with the decision (a new message runs at once).
            "waiting_for_decision": {"items": decision_items, "why": _decision_wait(decision_items)}
            if decision_items else None,
            # A coordinator is replaced when its context fills only where its runtime says at what size
            # (chats/recycle.py); otherwise only on an XO upgrade or an agent switch. None: not a
            # coordinator, never replaced.
            "replaced_when_full": native(runtime.features().features if runtime else {}, "context.replace_at")
            if role.endswith("-coordinator") else None,
        }
