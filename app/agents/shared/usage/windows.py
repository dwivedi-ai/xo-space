"""
Small helpers for usage figures: what period a window covers
(:func:`window_to_ms`), which time zone its days are in (:func:`window_zone`,
:func:`resolve_tz`), empty token totals and latency figures.

The usage service (``app/services/usage``) and an adapter's own usage views
both use them, so the same window means the same days in either.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from typing import Optional


def resolve_tz(tz: str) -> tzinfo:
    """tz='utc' → UTC; anything else → host local TZ (gateway parity)."""
    if tz == "utc":
        return timezone.utc
    return datetime.now().astimezone().tzinfo or timezone.utc


def empty_tokens() -> dict:
    return {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}


def reset_time(stamp: Optional[str]) -> Optional[datetime]:
    """When a usage window resets, from its ISO stamp; None without a readable one."""
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def window_zone(window: dict | None) -> tzinfo:
    """The zone a window's days are in: a ``days`` window's own (``tz``), else
    UTC, as an explicit ``start``/``end`` window is."""
    if window and "days" in window and "start" not in window and "end" not in window:
        return resolve_tz(window.get("tz", "local"))
    return timezone.utc


def _latency_stats(vals: list) -> dict:
    if not vals:
        return {"count": 0, "avgMs": 0, "p95Ms": 0, "minMs": 0, "maxMs": 0}
    s = sorted(vals)
    p95_idx = max(0, int(len(s) * 0.95) - 1)
    return {
        "count": len(s),
        "avgMs": round(sum(s) / len(s)),
        "p95Ms": s[p95_idx],
        "minMs": s[0],
        "maxMs": s[-1],
    }


def window_to_ms(window: dict | None) -> tuple[Optional[int], Optional[int], int]:
    """Resolve a unified window dict to (start_ms, end_ms, range_days).

      {"days": N, "tz": "local"|"utc"}            → gateway parseDateRange
      {"start": "YYYY-MM-DD", "end": "YYYY-MM-DD"} → explicit (UTC)
      None / empty                                 → no filter
    """
    if not window:
        return None, None, 0
    if "start" in window or "end" in window:
        s = window.get("start"); e = window.get("end")
        start_ms = (
            int(datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
            if s else None
        )
        end_ms = (
            int(datetime.strptime(e, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000) + 86_400_000 - 1
            if e else None
        )
        if start_ms and end_ms:
            range_days = max(1, (end_ms + 1 - start_ms) // 86_400_000)
        else:
            range_days = 0
        return start_ms, end_ms, int(range_days)
    if "days" in window:
        days = int(window["days"])
        tz = window.get("tz", "local")
        z = resolve_tz(tz)
        today_start = datetime.now(z).replace(hour=0, minute=0, second=0, microsecond=0)
        start_ms = int((today_start - timedelta(days=days - 1)).timestamp() * 1000)
        end_ms = int((today_start + timedelta(days=1)).timestamp() * 1000) - 1
        return start_ms, end_ms, days
    return None, None, 0
