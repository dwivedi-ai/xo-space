"""What a live session keeps about itself: who it is, its running turn, its input, the calls it holds."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Literal

from app.agents.shared import contract as c
from app.services.engine.forged_tags import EnvelopeScanner
from app.services.engine.model import CallRef
from app.services.engine.records import Ids

#: How long ``close`` gives the process to exit before SIGKILL.
CLOSE_GRACE_S = 5.0
#: Why a turn's input was handed back, for the resume note.
CRASHED = "because the CLI stopped unexpectedly"
#: A close the engine makes itself (not a Stop): the turn it ends is handed back.
STOP_CLOSE = "stopped"

Outcome = Literal["completed", "consumed", "handed_back", "retry"]
#: How far a turn its agent ended itself has gone (``Turn.ended``): comms
#: recorded the ending call; the CLI has handed its result back to the model;
#: the model went on, so the turn is being interrupted.
Ended = Literal["called", "returned", "cut"]


@dataclass(frozen=True)
class Meta:
    """What never changes for a session once created."""

    id: str
    agent: str
    role: str
    preset: str
    chat_id: str | None
    thread_ts: str | None
    project_pid: str | None
    project: str                 # the round-robin key: its chat, else its project's name

    @property
    def ids(self) -> Ids:
        return Ids(self.id, self.chat_id, self.thread_ts)


@dataclass
class Turn:
    id: str
    origin: str
    started: float                       # monotonic
    first_token: float | None = None
    waiting_ms: int = 0
    steps: int = 0
    tool_calls: int = 0
    last_title: str | None = None
    usage: c.TokenUsage | None = None
    rate_limit: dict[str, Any] | None = None
    error_code: str | None = None
    retryable: c.Error | None = None     # a retryable, non-fatal error the runtime reported
    crashed: bool = False                # the runtime said the CLI died during it (Error process_died)
    stopped_by: str | None = None
    ended: Ended | None = None           # its agent ended it itself (``no_reply_needed``)
    forged: bool = False                 # its output opened one of XO's own message tags (``app/services/engine/forged_tags.py``)
    output_block: str | None = None      # the text block being scanned for one
    output_scan: EnvelopeScanner = field(default_factory=EnvelopeScanner)
    began: dict[str, int] = field(default_factory=dict)     # block or call → the latest stored event as it began


@dataclass
class Held:
    """A CLI call waiting for the person."""

    request_id: str
    kind: str                            # permission | question
    call: CallRef
    since: float                         # monotonic
    future: asyncio.Future
    item_id: str | None = None
    deciding: bool = False               # a decision's write is in flight: a second one is refused
    run: str | None = None               # the sub-agent whose call it is; None = the root agent
    questions: tuple[str, ...] = ()      # a question's ids, to answer each when it is withdrawn


@dataclass
class Input:
    """An input the CLI is working on: from the engine's send (or a turn the
    CLI starts on its own) until the runtime says the CLI has nothing left to
    do for it (``SessionIdle``) or the process ends (ch 01 §5.2). One input
    can give several turns: the gap between a background worker's end and
    the turn the CLI then starts on its own is part of it (ch 02 §4.3).
    ``resulted``: a turn ended and none has started since, so a
    ``SessionIdle`` now ends this input; one before that is a late or
    repeated idle from earlier and changes nothing."""

    resulted: bool = False


@dataclass
class _Facts:
    """What the session's state is computed from."""

    starting: bool = True
    stopping: bool = False
    closed: bool = False
    turn: Turn | None = None
    input: Input | None = None
    held: dict[str, Held] = field(default_factory=dict)
    runs: set[str] = field(default_factory=set)
    ended_runs: set[str] = field(default_factory=set)     # ended in this process: a snapshot never revives one
    snapshot_runs: set[str] = field(default_factory=set)  # known only from snapshots, so they end by leaving one
    foreground_runs: set[str] = field(default_factory=set)  # started as part of the turn: they end with it
    hidden_runs: set[str] = field(default_factory=set)      # internal (``RunInfo.hidden``): the person never sees them
    parked_on_close: bool = False
