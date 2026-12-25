"""On-demand project and Space presentation for runtimes with native usage views.

These surfaces historically combine session-index counters with observed events.
The global native usage routes have a different contract.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from app.routers.projects._activity_presenter import zero_filled_dates
from app.schemas.projects.activity import (
    DailyBreakdownEntry,
    MessageCounts,
    ModelUsageWithTotals,
    SessionCostSummary,
    TokenTotals,
    ToolUsage,
    ToolUsageEntry,
)


def rolling_key_for(days: int) -> str:
    return "30d" if days > 7 else "7d"


def provider_for_model(stats: dict, model: str) -> str:
    return stats["providers"].get(model, "")


def by_day_from_stats(stats: dict) -> dict[str, dict]:
    bd = stats.get("by_day")
    return bd if isinstance(bd, dict) else {}


def _by_model_from_stats(stats: dict, days: int) -> dict[str, dict]:
    rolling = (stats.get("rolling") or {}).get(rolling_key_for(days)) or {}
    by_model = rolling.get("by_model") or {}
    out: dict[str, dict] = {}
    if isinstance(by_model, dict):
        for model, t in by_model.items():
            if not isinstance(t, dict):
                continue
            inp = int(t.get("input", 0) or 0)
            outp = int(t.get("output", 0) or 0)
            if inp + outp <= 0:
                continue
            out[str(model)] = {"input": inp, "output": outp}
    return out


def model_call_counts_from_by_day(by_day: dict[str, dict], dates: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for d in dates:
        day = by_day.get(d) or {}
        bm = (day.get("by_model") or {}) if isinstance(day, dict) else {}
        if not isinstance(bm, dict):
            continue
        for model, entry in bm.items():
            if not isinstance(entry, dict):
                continue
            counts[str(model)] = counts.get(str(model), 0) + int(entry.get("count", 0) or 0)
    return counts


def model_usage_with_totals(stats: dict, days: int) -> list[ModelUsageWithTotals]:
    by_day = by_day_from_stats(stats)
    counts = model_call_counts_from_by_day(by_day, zero_filled_dates(days))
    entries: list[ModelUsageWithTotals] = []
    for model, t in _by_model_from_stats(stats, days).items():
        total = t["input"] + t["output"]
        entries.append(
            ModelUsageWithTotals(
                provider=provider_for_model(stats, model),
                model=model,
                count=int(counts.get(model, 0)),
                totals=TokenTotals(
                    input=t["input"],
                    output=t["output"],
                    cacheRead=0,
                    cacheWrite=0,
                    totalTokens=total,
                    totalCost=0.0,
                    inputCost=0.0,
                    outputCost=0.0,
                    cacheReadCost=0.0,
                    cacheWriteCost=0.0,
                    missingCostEntries=0,
                ),
            )
        )
    entries.sort(key=lambda e: e.totals.totalTokens, reverse=True)
    return entries


def tool_usage_from_stats(stats: dict, days: int) -> ToolUsage:
    rolling = (stats.get("rolling") or {}).get(rolling_key_for(days)) or {}
    by_tool = rolling.get("by_tool") or {}
    tools: list[ToolUsageEntry] = []
    if isinstance(by_tool, dict):
        for name, count in by_tool.items():
            n = int(count or 0)
            if n <= 0:
                continue
            tools.append(ToolUsageEntry(name=str(name), count=n))
    tools.sort(key=lambda t: t.count, reverse=True)
    total = sum(t.count for t in tools)
    return ToolUsage(totalCalls=total, uniqueTools=len(tools), tools=tools)


def _message_counts_for_row(row: dict) -> MessageCounts:
    by_role_raw = row.get("messageCountByRole")
    by_role = by_role_raw if isinstance(by_role_raw, dict) else {}
    return MessageCounts(
        total=int(row.get("messageCount", 0) or 0),
        user=int(by_role.get("user", 0) or 0),
        assistant=int(by_role.get("assistant", 0) or 0),
        toolCalls=int(row.get("toolCallCount", 0) or 0),
        toolResults=int(by_role.get("toolResults", 0) or 0),
        errors=int(by_role.get("errors", 0) or 0),
    )


def _tool_usage_for_session(stats: dict, native_session_id: str) -> ToolUsage:
    if not native_session_id:
        return ToolUsage(totalCalls=0, uniqueTools=0, tools=[])
    by_session = stats.get("by_session") or {}
    row = by_session.get(native_session_id) or {}
    tools_raw = row.get("tools") if isinstance(row, dict) else None
    if not isinstance(tools_raw, dict):
        return ToolUsage(totalCalls=0, uniqueTools=0, tools=[])
    entries = [
        ToolUsageEntry(name=str(n), count=int(c or 0))
        for n, c in tools_raw.items() if int(c or 0) > 0
    ]
    entries.sort(key=lambda t: t.count, reverse=True)
    total = sum(t.count for t in entries)
    return ToolUsage(totalCalls=total, uniqueTools=len(entries), tools=entries)


def _model_usage_for_session(
    stats: dict, native_session_id: str
) -> list[ModelUsageWithTotals]:
    if not native_session_id:
        return []
    by_session = stats.get("by_session") or {}
    row = by_session.get(native_session_id) or {}
    bm = row.get("by_model") if isinstance(row, dict) else None
    if not isinstance(bm, dict):
        return []
    entries: list[ModelUsageWithTotals] = []
    for model, t in bm.items():
        if not isinstance(t, dict):
            continue
        inp = int(t.get("input", 0) or 0)
        outp = int(t.get("output", 0) or 0)
        if inp + outp <= 0:
            continue
        entries.append(ModelUsageWithTotals(
            provider=provider_for_model(stats, str(model)),
            model=str(model),
            count=0,  # stats.by_session.by_model carries tokens only
            totals=TokenTotals(
                input=inp, output=outp,
                cacheRead=0, cacheWrite=0, totalTokens=inp + outp,
                totalCost=0.0, inputCost=0.0, outputCost=0.0,
                cacheReadCost=0.0, cacheWriteCost=0.0, missingCostEntries=0,
            ),
        ))
    entries.sort(key=lambda e: e.totals.totalTokens, reverse=True)
    return entries


def _daily_breakdown_for_dates(
    by_day: dict[str, dict], dates: list[str]
) -> list[DailyBreakdownEntry]:
    out: list[DailyBreakdownEntry] = []
    for d in dates:
        day = by_day.get(d) or {}
        tk = (day.get("tokens") or {}) if isinstance(day, dict) else {}
        out.append(DailyBreakdownEntry(
            date=d,
            tokens=int(tk.get("input", 0) or 0) + int(tk.get("output", 0) or 0),
            cost=0.0,
        ))
    return out


def _duration_ms_for_session(stats: dict, native_session_id: str) -> Optional[int]:
    if not native_session_id:
        return None
    by_session = stats.get("by_session") or {}
    row = by_session.get(native_session_id)
    if not isinstance(row, dict):
        return None
    d = row.get("duration_ms")
    return int(d) if isinstance(d, (int, float)) else None


def _activity_dates(first_ms: Optional[int], last_ms: Optional[int]) -> list[str]:
    if not first_ms or not last_ms:
        return []
    from datetime import timedelta
    if last_ms < first_ms:
        last_ms = first_ms
    start = datetime.fromtimestamp(first_ms / 1000, tz=timezone.utc).date()
    end = datetime.fromtimestamp(last_ms / 1000, tz=timezone.utc).date()
    n = (end - start).days
    return [(start + timedelta(days=i)).isoformat() for i in range(n + 1)]


def session(composite_key: str, row: dict, stats: dict, workspace: bool) -> SessionCostSummary:
    usage = row.get("usage") or {}
    inp = int(usage.get("input_tokens", 0) or 0)
    out = int(usage.get("output_tokens", 0) or 0)
    cache_read = int(usage.get("cache_read_input_tokens", 0) or 0)
    cache_write = int(usage.get("cache_creation_input_tokens", 0) or 0)
    total = inp + out + cache_read + cache_write
    native = row.get("nativeSessionId") or ""
    first_act = row.get("firstActivity") or row.get("updatedAt")
    last_act = row.get("lastActivity") or row.get("updatedAt")

    duration_ms: Optional[int] = None
    dates: list[str] = []
    daily_breakdown: list[DailyBreakdownEntry] = []
    if not workspace:
        duration_ms = _duration_ms_for_session(stats, native)
        dates = _activity_dates(first_act, last_act)
        if dates:
            daily_breakdown = _daily_breakdown_for_dates(
                by_day_from_stats(stats), dates,
            )

    return SessionCostSummary(
        sessionId=composite_key,
        sessionFile=f"{native}.jsonl" if native else "",
        firstActivity=first_act,
        lastActivity=last_act,
        durationMs=duration_ms,
        activityDates=dates,
        input=inp,
        output=out,
        cacheRead=cache_read,
        cacheWrite=cache_write,
        totalTokens=total,
        totalCost=0.0,
        inputCost=0.0,
        outputCost=0.0,
        cacheReadCost=0.0,
        cacheWriteCost=0.0,
        missingCostEntries=0,
        dailyBreakdown=daily_breakdown,
        dailyLatency=[],
        dailyModelUsage=[],
        messageCounts=_message_counts_for_row(row),
        toolUsage=_tool_usage_for_session(stats, native),
        modelUsage=[] if workspace else _model_usage_for_session(stats, native),
    )


def summary(sessionslist, stats, days, workspace):
    summary_window_days = days or 30
    per_session = [session(k, r, stats, workspace) for k, r in sessionslist.items()]
    inp = sum(s.input for s in per_session)
    out = sum(s.output for s in per_session)
    cr = sum(s.cacheRead for s in per_session)
    cw = sum(s.cacheWrite for s in per_session)
    first_act = min((s.firstActivity for s in per_session if s.firstActivity), default=None)
    last_act = max((s.lastActivity for s in per_session if s.lastActivity), default=None)
    agg_msg = MessageCounts(
        total=sum(s.messageCounts.total for s in per_session),
        user=sum(s.messageCounts.user for s in per_session),
        assistant=sum(s.messageCounts.assistant for s in per_session),
        toolCalls=sum(s.messageCounts.toolCalls for s in per_session),
        toolResults=sum(s.messageCounts.toolResults for s in per_session),
        errors=sum(s.messageCounts.errors for s in per_session),
    )

    activity_dates = [] if workspace else _activity_dates(first_act, last_act)
    return SessionCostSummary(
        sessionId="all-projects" if workspace else "all",
        sessionFile=f"{len(per_session)} files",
        firstActivity=first_act,
        lastActivity=last_act,
        durationMs=None,
        activityDates=activity_dates,
        input=inp, output=out, cacheRead=cr, cacheWrite=cw,
        totalTokens=inp + out + cr + cw,
        totalCost=0.0, inputCost=0.0, outputCost=0.0,
        cacheReadCost=0.0, cacheWriteCost=0.0, missingCostEntries=0,
        dailyBreakdown=_daily_breakdown_for_dates(by_day_from_stats(stats), activity_dates),
        dailyLatency=[], dailyModelUsage=[],
        messageCounts=agg_msg,
        toolUsage=tool_usage_from_stats(stats, summary_window_days),
        modelUsage=model_usage_with_totals(stats, summary_window_days),
        sessionCount=len(per_session),
        sessions=per_session,
    )
