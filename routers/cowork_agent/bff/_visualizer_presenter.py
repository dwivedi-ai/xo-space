"""Shared presentation helpers for the visualizer BFF routers (project and workspace
scope): query errors and the UTC day list.

Everything here is a pure function of its arguments (no scope, no I/O). Usage
figures come from the usage service (``_usage_views``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException


# ── small shared utilities ────────────────────────────────────────────────────


def bad_query(message: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": "invalid_query", "message": message},
    )


def check_dates(start: Optional[str], end: Optional[str]) -> None:
    try:
        if start:
            datetime.strptime(start, "%Y-%m-%d")
        if end:
            datetime.strptime(end, "%Y-%m-%d")
    except ValueError as exc:
        raise bad_query("start / end must be YYYY-MM-DD") from exc


def zero_filled_dates(days: int) -> list[str]:
    today = datetime.now(timezone.utc)
    return [
        (today - timedelta(days=days - 1 - i)).strftime("%Y-%m-%d")
        for i in range(days)
    ]
