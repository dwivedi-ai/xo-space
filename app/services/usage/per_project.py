"""Project and Space usage from stored telemetry and native adapter observations.

Native contributions use the same session index, augment counters, and observed
event types as these pages historically displayed. Composite keys identify
session links on both surfaces.
"""
from __future__ import annotations

from collections import Counter
from functools import cached_property
from typing import Optional

from app.agents.shared.loader import try_load_capability
from app.services.usage import combine
from app.agents.shared.usage.project_events import rollup
from app.services.usage import native as native_views

from fastapi import Response
from pydantic_core import to_json

from app.services import usage as telemetry

#: Fields the usage service's summaries carry that these screens' wire shape doesn't.
_NOT_ON_THE_WIRE = ("dailyMessageCounts", "latency")


class Scope:
    """One project's sessions (``project_id``) or every project's (None), over the
    session index ``rows`` (``{composite key: row}``; a Space row carries ``_project_id``)."""

    def __init__(self, project_id: Optional[str], rows: dict[str, dict]) -> None:
        native_runtimes = {r.name for r in telemetry.runtimes() if not r.served}
        placed = telemetry.project_sessions(project_id)
        self.keys: dict[str, str] = {}
        self.workspace = project_id is None
        self.index_rows = {key: {**row, "_project_id": row.get("_project_id") or project_id}
                           for key, row in rows.items()}
        self.readers = {}
        self.native_links = {}
        also = set()
        for key, row in rows.items():
            native, backend = row.get("nativeSessionId"), row.get("backend")
            if not isinstance(native, str) or not native:
                continue
            self.keys.setdefault(native, key)
            if isinstance(backend, str) and backend in native_runtimes:
                if backend not in self.readers:
                    module = try_load_capability("usage", agent=backend)
                    self.readers[backend] = getattr(module, "project_usage", None)
                if self.readers[backend] is None:
                    also.add((backend, native))
                else:
                    self.native_links[key] = row.get("_project_id") or project_id
        self.usage = telemetry.usage(keep=set(placed) | also, narrow=project_id is not None)

    @cached_property
    def native_rows(self):
        # Session identity comes from the index even before any usage is recorded.
        stored = self.usage.recorded_sessions()
        stored_ids = Counter(native for _, native in stored)
        indexed_ids = Counter(row.get("nativeSessionId") for row in self.index_rows.values())
        links = dict(self.native_links)
        for key, row in self.index_rows.items():
            native = row.get("nativeSessionId")
            # Older indexes can lack/stale their backend field. Prefer the composite
            # key's runtime; use ID alone only when both sides are unambiguous.
            recorded = ((row.get("backend"), native) in stored or (key.split(":", 1)[0], native) in stored
                        or (stored_ids[native] == 1 and indexed_ids[native] == 1))
            if not recorded and key not in self.native_links:
                links[key] = row["_project_id"]
        return {key: self.index_rows[key] for key in links}

    @cached_property
    def native_stats(self):
        parts = []
        for backend, reader in self.readers.items():
            if reader is not None:
                rows = {k: r for k, r in self.native_rows.items() if r.get("backend") == backend}
                for native, result in reader.observed(rows):
                    parts.append((native, result, getattr(reader, "provider_for_model", None)))
        return rollup(parts)

    def key(self, native: Optional[str]) -> str:
        return self.keys.get(native or "", native or "")


def _window(days: Optional[int], start: Optional[str], end: Optional[str], default_days: int) -> dict:
    if start or end:
        return {"start": start, "end": end, "tz": "utc"}
    return {"days": days or default_days, "tz": "utc"}


def _fit(summary: dict, scope: Scope) -> dict:
    """A service summary in these screens' shape: composite keys, no extra fields."""
    for k in _NOT_ON_THE_WIRE:
        summary.pop(k, None)
    summary["sessionCount"] = summary.get("sessionCount")
    summary["sessionFile"] = summary.get("sessionFile") or ""
    if summary.get("sessionId") not in (None, "all"):
        summary["sessionId"] = scope.key(summary["sessionId"])
    summary["sessions"] = [_fit(s, scope) for s in summary["sessions"]] if summary.get("sessions") is not None else None
    return summary


def summary(scope: Scope, days: Optional[int], start: Optional[str], end: Optional[str]) -> Response:
    """The page's answer as JSON: a SessionCostSummary, written out once."""
    window = _window(days, start, end, 30)
    result = scope.usage.summary(window=window, detail=False) if scope.usage.keep else {"error": "no sessions"}
    out = None if "error" in result else _fit(result, scope)
    if scope.native_rows or out is None:
        other = native_views.summary(scope.native_rows, scope.native_stats, days or 30, scope.workspace).model_dump()
        out = other if out is None else combine.add_summary(out, other)
    if scope.workspace:
        out["sessionId"] = "all-projects"
    return Response(to_json({k: v for k, v in out.items() if k not in _NOT_ON_THE_WIRE}), media_type="application/json")
