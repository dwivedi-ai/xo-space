"""Normalised event types — the API the sinks consume."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional


_LATENCY_MAX_S = 600  # 10 min — matches the canonical /api/usage clamp


def compute_latency_ms(user_ts: str, assistant_ts: str) -> Optional[int]:
    """User→assistant wall-clock delta in ms, or None if out-of-range.

    Both args are ISO-8601 timestamps. Returns ``None`` when either
    ts is malformed, when the delta is negative (clock skew / out-
    of-order events), or when it exceeds :data:`_LATENCY_MAX_S`
    (treated as a pause/resume rather than a real response time —
    same semantics the canonical aggregator uses; see the
    ``usage`` capability of an adapter).
    """
    try:
        u = datetime.fromisoformat(user_ts.replace("Z", "+00:00"))
        a = datetime.fromisoformat(assistant_ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        return None
    delta = (a - u).total_seconds()
    if 0 <= delta <= _LATENCY_MAX_S:
        return int(delta * 1000)
    return None


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    """Base class for every normalised event.

    Every event has a timestamp (ISO-8601 UTC), the native session id
    (the id the agent's own log gives the session), and the
    runtime name. Sinks key state by ``(runtime, native_session_id)``.

    ``project_id`` is filled in by the source layer (a source's log filter
    is stateless and doesn't know it; the source knows which project the
    jsonl belongs to and back-fills via ``dataclasses.replace`` before
    handing events to the watcher loop). Defaults to ``""`` so the
    filter can construct events without it; sinks reject empty.
    """

    ts: str
    native_session_id: str
    runtime: str  # the active agent's name (adapter directory name)
    project_id: str = ""


# ── Session lifecycle ────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionFirstSeen(Event):
    """First event the watcher has ever observed for this session.

    Emitted exactly once per session by the source layer (deduped via
    session-id seen-set). The sinks treat this as ``session.started``
    for timeline purposes.

    ``cwd`` is the authoritative working-directory string the runtime
    reported on its first event. The source layer cross-checks
    against the encoded directory before emitting this event.
    """

    cwd: str


# ── Per-event observations ───────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, kw_only=True)
class MessageObserved(Event):
    """One message in the session log. ``role`` ∈ {``user``,
    ``assistant``}. ``model`` is set on assistant messages only.
    """

    role: str
    model: Optional[str] = None


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageObserved(Event):
    """Token usage attached to an assistant turn (or a synthetic
    cumulative measure for runtimes that emit usage out-of-band).

    The watcher's stats sink aggregates these per session-day-model.

    ``latency_ms`` is the wall-clock gap between the preceding user
    message and this assistant turn, in milliseconds. ``None`` when
    the source can't derive it (user message preceded the watcher's
    offset, or the backend doesn't surface per-turn timing).
    The stats sink only accumulates non-None values.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    model: Optional[str] = None
    latency_ms: Optional[int] = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolUseObserved(Event):
    """A tool_use event (the tool **name** only — never the inputs).

    Tools that create or update a task are excluded: the source layer
    turns those into :class:`TaskCreated`/:class:`TaskStatusChanged`.
    """

    tool: str


# ── File touches (project-relative paths only) ──────────────────────────────


@dataclass(frozen=True, slots=True, kw_only=True)
class FileTouched(Event):
    """A file an agent edited or wrote, as a project-relative path.

    Built by the source layer only after re-anchoring the absolute path
    in the tool's input against the session's project root. If the
    path escapes the project, the source drops the event entirely.

    ``created`` is True iff the tool made a new file.
    """

    relative_path: str
    created: bool = False


# ── Tasks (todos) ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskCreated(Event):
    """User-visible task assignment — emitted by the source layer
    once the task's id is known.
    """

    task_id: str
    content: str
    description: Optional[str] = None
    active_form: Optional[str] = None


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskStatusChanged(Event):
    """A task's new status."""

    task_id: str
    status: str


# ── Workitems (workitems-plan §8) ────────────────────────────────────────────
# Unlike everything above, no workitem event ever comes out of a transcript:
# ``workitems.json`` and ``claims.json`` have no runtime that writes them, so
# the stores are the only source and the API is the only way in.


#: The workitem lifecycle vocabulary (workitems-plan §8), declared **once**.
WORKITEM_ACTIONS: frozenset[str] = frozenset(
    {
        "created",
        "adopted",
        "assigned",
        "claimed",
        "released",
        "closed",
        "reopened",
        "deleted",
    }
)


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkitemEvent(Event):
    """One workitem lifecycle transition, ``action`` ∈ :data:`WORKITEM_ACTIONS`."""

    # Re-declared with defaults rather than forced on every call site: most
    # workitem transitions genuinely have neither, and a required field whose
    # honest value is ``""`` invites a placeholder.
    native_session_id: str = ""
    runtime: str = ""

    action: str
    workitem_id: str
    title: Optional[str] = None
    kind: Optional[str] = None
    repo: Optional[str] = None
    number: Optional[int] = None
    assignee: Optional[str] = None
    state_reason: Optional[str] = None
