"""Pydantic response models for the visualizer BFF endpoints."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict

from services.cowork_agent.visualizer.peers_store import (
    VALID_ROLES as _PEER_ROLES,
)
from services.cowork_agent.visualizer.todo_status import TodoStatus
from services.cowork_agent.visualizer.workitem_projection import (
    ISSUE_STATE_REASONS as _ISSUE_STATE_REASONS,
    ISSUE_STATES as _ISSUE_STATES,
)


# ── Base config: extra=forbid everywhere ──────────────────────────────────────


class _ForbidExtra(BaseModel):
    """Base for every response model — extra keys raise."""

    model_config = ConfigDict(extra="forbid")


# ── /usage/analytics ──────────────────────────────────────────────────────────


class AnalyticsStats(_ForbidExtra):
    totalCost: float
    totalTokens: int
    totalMessages: int
    avgLatencyMs: int


class CostAndTokensEntry(_ForbidExtra):
    date: str
    tokens: int
    cost: float


class MessagesEntry(_ForbidExtra):
    date: str
    total: int
    user: int
    assistant: int
    toolCalls: int


class PerformanceEntry(_ForbidExtra):
    date: str
    avgMs: int
    p95Ms: int
    minMs: int
    maxMs: int


class ToolUsageEntry(_ForbidExtra):
    name: str
    count: int


class ToolUsage(_ForbidExtra):
    totalCalls: int
    uniqueTools: int
    tools: list[ToolUsageEntry]


class ModelUsageEntry(_ForbidExtra):
    model: str
    provider: str
    calls: int
    tokens: int
    cost: float


class UsageAnalyticsResponse(_ForbidExtra):
    stats: AnalyticsStats
    costAndTokens: list[CostAndTokensEntry]
    messages: list[MessagesEntry]
    performance: list[PerformanceEntry]
    toolUsage: ToolUsage
    modelUsage: list[ModelUsageEntry]


# ── /usage/summary/card ───────────────────────────────────────────────────────


class DailyCostEntry(_ForbidExtra):
    date: str
    cost: float
    tokens: int
    messages: int


class UsageSummaryCardResponse(_ForbidExtra):
    days: int
    totalCost: float
    totalMessages: int
    totalTokens: int
    dailyCost: list[DailyCostEntry]


# ── /usage/summary (the full SessionCostSummary) ──────────────────────────────


class TokenTotals(_ForbidExtra):
    input: int
    output: int
    cacheRead: int
    cacheWrite: int
    totalTokens: int
    totalCost: float
    inputCost: float
    outputCost: float
    cacheReadCost: float
    cacheWriteCost: float
    missingCostEntries: int


class DailyBreakdownEntry(_ForbidExtra):
    date: str
    tokens: int
    cost: float


class DailyLatencyEntry(_ForbidExtra):
    date: str
    count: int
    avgMs: int
    p95Ms: int
    minMs: int
    maxMs: int


class DailyModelUsageEntry(_ForbidExtra):
    date: str
    provider: str
    model: str
    tokens: int
    cost: float
    count: int


class MessageCounts(_ForbidExtra):
    total: int
    user: int
    assistant: int
    toolCalls: int
    toolResults: int
    errors: int


class ModelUsageWithTotals(_ForbidExtra):
    provider: str
    model: str
    count: int
    totals: TokenTotals


class SessionCostSummary(_ForbidExtra):
    """One session's full cost+activity summary OR the aggregate
    across many."""

    sessionId: str
    sessionFile: str
    firstActivity: Optional[int] = None
    lastActivity: Optional[int] = None
    durationMs: Optional[int] = None
    activityDates: list[str] = []

    input: int = 0
    output: int = 0
    cacheRead: int = 0
    cacheWrite: int = 0
    totalTokens: int = 0
    totalCost: float = 0.0
    inputCost: float = 0.0
    outputCost: float = 0.0
    cacheReadCost: float = 0.0
    cacheWriteCost: float = 0.0
    missingCostEntries: int = 0

    dailyBreakdown: list[DailyBreakdownEntry] = []
    dailyLatency: list[DailyLatencyEntry] = []
    dailyModelUsage: list[DailyModelUsageEntry] = []

    messageCounts: MessageCounts = MessageCounts(
        total=0, user=0, assistant=0, toolCalls=0, toolResults=0, errors=0
    )
    toolUsage: ToolUsage = ToolUsage(totalCalls=0, uniqueTools=0, tools=[])
    modelUsage: list[ModelUsageWithTotals] = []

    # Only populated on the workspace/aggregate ``/usage/summary`` —
    # absent on a single-session ``/usage/sessions/{id}`` response.
    sessionCount: Optional[int] = None
    sessions: Optional[list["SessionCostSummary"]] = None


# ── /usage/sessions ───────────────────────────────────────────────────────────


class SessionListItem(_ForbidExtra):
    sessionId: str
    sessionFile: str
    messageCount: int
    totalTokens: int
    totalCost: float
    firstActivity: Optional[int] = None
    lastActivity: Optional[int] = None
    # Workspace scope adds projectId; project scope omits.
    projectId: Optional[str] = None


class SessionListResponse(_ForbidExtra):
    # Present on project scope (filterable by ``agent_id``); omitted on
    # workspace scope where multiple agents may appear in one list.
    agentId: Optional[str] = None
    count: int
    sessions: list[SessionListItem]


# ── /todos ────────────────────────────────────────────────────────────────────


class Todo(_ForbidExtra):
    id: str
    content: str
    # Declared, not just documented: the wire used to accept any string here,
    # so the one enumeration the OpenAPI consumers see was absent.
    status: TodoStatus
    # Optional runtime-specific extensions allowed by the schema's
    # ``additionalProperties: true`` on the todo definition.
    description: Optional[str] = None
    active_form: Optional[str] = None
    # Schema 2 (syncplan §5.5).
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    # Soft delete: the tombstone is deliberately NOT a status value.
    deleted_at: Optional[str] = None
    deleted_by: Optional[str] = None


class SessionTodos(_ForbidExtra):
    runtime: str
    source_file: Optional[str] = None
    session_started_at: Optional[str] = None
    todos: list[Todo]


class TodosResponse(_ForbidExtra):
    project_id: str
    updated_at: Optional[str] = None
    sessions: dict[str, SessionTodos]


# Request bodies for the agent-facing todos CRUD endpoints.


class CreateTodoRequest(_ForbidExtra):
    """POST /api/xo-projects/{id}/todos — create a new todo.

    ``runtime`` is required so the watcher's read path can keep them
    discriminable from Claude-derived rows. ``session_id`` defaults
    to the ``"_project"`` pseudo-session so callers that don't have
    a session concept don't have to invent one. Both fields are
    sanitised (alnum + a small set of separators) before any FS
    touch.
    """

    runtime: str
    content: str
    description: Optional[str] = None
    active_form: Optional[str] = None
    session_id: Optional[str] = None
    # Deliberately a plain string, NOT ``TodoStatus``: the store validates it
    # and the routes map that to the documented ``400 invalid_status``.
    status: Optional[str] = None  # defaults to "pending" server-side


class UpdateTodoRequest(_ForbidExtra):
    """PATCH /api/xo-projects/{id}/todos/{todo_id}.

    All fields optional — only those provided are touched. ``status``
    is the common case; ``content`` / ``description`` / ``active_form``
    let runtimes refine the todo after creation.
    """

    status: Optional[str] = None
    content: Optional[str] = None
    description: Optional[str] = None
    active_form: Optional[str] = None


class DeleteTodoResponse(_ForbidExtra):
    """DELETE /api/xo-projects/{id}/todos/{todo_id} — idempotent
    (returns ``deleted: false`` when the todo wasn't present)."""

    project_id: str
    todo_id: str
    deleted: bool


# ── /peers ────────────────────────────────────────────────────────────────────
# The wire shape of ``<project>/.xo/peers.json`` — the collaborator roster —
# and the request bodies for its CRUD surface.


#: The role vocabulary, *derived* from the store's own frozenset rather than
#: re-typed here, for the reason ``IssueState`` is: the store is already
#: the one definition, so the enum the OpenAPI schema publishes cannot drift
#: from the one the store validates against.
PeerRole = Literal[*sorted(_PEER_ROLES)]


class Peer(_ForbidExtra):
    """One collaborator, as served."""

    user_id: str
    # ``Literal`` so the OpenAPI schema carries the enum, and coerced rather
    # than trusted on the read path (``_coerce_peer_role``): a synced ``.xo/``
    # is restored wholesale from somewhere else, so "the store wrote it" is not
    # the same claim as "this process wrote it", and one odd row must not take
    # the whole roster down with it.
    role: PeerRole
    added_at: Optional[str] = None
    endpoint: Optional[str] = None
    label: Optional[str] = None


class PeersResponse(_ForbidExtra):
    """``GET /peers`` — the roster, oldest first."""

    project_id: str
    updated_at: Optional[str] = None
    peers: list[Peer]


class CreatePeerRequest(_ForbidExtra):
    """POST /api/xo-projects/{id}/peers — add a collaborator."""

    user_id: str
    role: str
    label: Optional[str] = None
    endpoint: Optional[str] = None


#: The nullable pair — the fields for which "absent" and "null" are different
#: requests. ``role`` is not nullable, so absent and null mean the same thing
#: there.
_PEER_NULLABLE_FIELDS: tuple[str, ...] = ("label", "endpoint")


class UpdatePeerRequest(_ForbidExtra):
    """PATCH /api/xo-projects/{id}/peers/{user_id}."""

    role: Optional[str] = None
    label: Optional[str] = None
    endpoint: Optional[str] = None

    def store_kwargs(self) -> dict:
        """The keyword arguments to hand ``peers_store.update_peer``."""
        supplied = self.model_fields_set
        kwargs: dict = {"role": self.role}
        for field in _PEER_NULLABLE_FIELDS:
            if field in supplied:
                kwargs[field] = getattr(self, field)
        return kwargs


class DeletePeerResponse(_ForbidExtra):
    """
    DELETE /api/xo-projects/{id}/peers/{user_id} — idempotent (returns
    ``deleted: false`` when the peer was not on the roster).
    """

    project_id: str
    user_id: str
    deleted: bool


# ── /activity ─────────────────────────────────────────────────────────────────


class OpenSession(_ForbidExtra):
    session_id: str
    runtime: Optional[str] = None
    agent: str
    user_id: str
    opened_at: str
    last_activity_at: str
    host: Optional[str] = None
    # Workspace scope tags each row with its project; project scope omits.
    project_id: Optional[str] = None


class ActivityResponse(_ForbidExtra):
    # Project scope sets project_id; workspace scope omits.
    project_id: Optional[str] = None
    updated_at: Optional[str] = None
    open_sessions: list[OpenSession]


# ── /timeline ─────────────────────────────────────────────────────────────────


class TimelineEvent(_ForbidExtra):
    ts: str
    type: str
    # The project's pid (.xo/project.json), on every line written since the
    # state root had folders; absent on older lines.
    pid: Optional[str] = None
    session_id: Optional[str] = None
    runtime: Optional[str] = None
    project_id: Optional[str] = None
    user_id: Optional[str] = None
    agent: Optional[str] = None
    outcome: Optional[str] = None
    todo: Optional[dict] = None
    todo_id: Optional[str] = None
    status: Optional[str] = None
    path: Optional[str] = None
    peer_user_id: Optional[str] = None
    files: Optional[list[str]] = None
    peers: Optional[list[str]] = None
    workitem_id: Optional[str] = None
    title: Optional[str] = None
    kind: Optional[str] = None
    issue: Optional[dict] = None
    assignee: Optional[str] = None
    state_reason: Optional[str] = None


class TimelineResponse(_ForbidExtra):
    project_id: Optional[str] = None
    events: list[TimelineEvent]
    next_cursor: Optional[str] = None


# ── /github/issues ──────────────────────────────────────────────────────────


#: The wire vocabularies, *derived* from the frozensets the route checks a
#: mirror row against rather than re-typed here.
IssueState = Literal[*sorted(_ISSUE_STATES)]
IssueStateReason = Literal[*sorted(_ISSUE_STATE_REASONS)]


class GithubIssueAssignee(_ForbidExtra):
    """
    One assignee as the mirror holds them. The avatar is optional because
    GitHub does not always return one, and a missing picture must not cost the
    login it belongs to.
    """

    login: str
    avatar_url: Optional[str] = None


class GithubIssue(_ForbidExtra):
    """One row of the mirror."""

    node_id: str
    number: int
    title: str
    state: Optional[IssueState] = None
    state_reason: Optional[IssueStateReason] = None
    assignees: list[GithubIssueAssignee] = []
    labels: Optional[list[str]] = None
    url: str
    updated_at: Optional[str] = None
    #: Work items are gone, so these three always hold their defaults. They
    #: stay because clients read them (xo-swarm's issue board: "adopted").
    adopted: bool = False
    workitem_id: Optional[str] = None
    in_progress: bool = False
    #: Who opened it; ``None`` for a deleted account or a row read before the
    #: poll fetched authors.
    author: Optional[GithubIssueAssignee] = None
    #: How many comments it has; ``None`` on a row read before the poll
    #: counted them.
    comment_count: Optional[int] = None


class GithubMirrorError(_ForbidExtra):
    """The last poll failure, structured rather than a bare string."""

    kind: str
    message: str
    at: Optional[str] = None


class GithubIssuesResponse(_ForbidExtra):
    """``GET /github/issues`` — the mirror."""

    project_id: str
    repo: Optional[str] = None
    fetched_at: Optional[str] = None
    error: Optional[GithubMirrorError] = None
    issues: list[GithubIssue] = []
    #: Every open issue, since nothing can be tracked any more.
    untracked: int = 0
    #: Always 0, kept for the same clients.
    tracked: int = 0
    # **Which empty this is** (issuesplan I3).
    state: Literal[
        "ok", "empty", "never_polled", "issues_disabled", "no_remote", "error"
    ] = "never_polled"
