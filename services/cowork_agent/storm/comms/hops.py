"""A hand-off between agents as it is recorded: the hop, the wake it queues, and where that wake stands."""

from __future__ import annotations

from typing import Any

from app.db.repositories import agent_tools as agent_tools_db, sessions as sessions_db, turns as turns_db
from services.cowork_agent.storm.chats import rows
from services.cowork_agent.storm.comms.calls import ToolCall
from services.cowork_agent.storm.engine import IntentRefused, SessionRefused, Wake, Writes, steered
from services.cowork_agent.storm.records import intents
from services.timestamps import parse_ts

#: How a hop between agents queues its receiver's input (ch 07 §4.1).
HANDOFF_PRIORITY = "next"


def _handoff(w: Writes, session_id: str, hop_id: str, text: str, reason: str, images: tuple[str, ...] = (),
             delivery: str | None = None, confirmed_runs: int | None = None) -> None:
    """Queue a hop's wake for its receiver. One the founder's Stop refuses
    (``Writes.wake``) refuses the whole call (``IntentRefused``): the agent
    hears its message didn't go, rather than having it dropped."""
    w.wake(session_id, Wake(id=f"deleg:{hop_id}", text=text, priority="now" if delivery == "now" else HANDOFF_PRIORITY,
                            reason=reason, images=images, delivery=delivery, confirmed_runs=confirmed_runs))
    if w.refused is not None:
        raise IntentRefused(w.refused)


def _running_turn(conn, session_id: str) -> dict[str, Any] | None:
    """The session's running turn: its id, what started it and when."""
    row = turns_db.latest_running_row(conn, session_id)
    return dict(zip(("id", "origin", "started_at"), row)) if row else None


def _receipt(w: Writes, wake_id: str, *, steers: bool = False) -> str:
    """A hop's ``receipt`` beside ``delivered``: what became of its wake, as its receiver takes it."""
    row = sessions_db.wake_delivery(w, wake_id)
    session_id, delivery = row
    hold = intents.session_run(w, session_id, parse_ts(w.now).timestamp())
    paused, status = sessions_db.paused_and_status(w, session_id)
    if paused or (hold is not None and hold.value == "paused"):
        return "held_paused"
    turn = _running_turn(w, session_id)
    if delivery == "now" or (turn is None and status != "running"):
        return "woke"
    return "joined_running_turn" if turn is not None and delivery == "add" and steers else "queued_for_next_turn"


async def _steers(t: ToolCall, session_id: str) -> bool:
    """Whether the session's runtime joins a message sent mid-turn to the running turn."""
    try:
        return steered((await t.engine.features(session_id)).features)
    except SessionRefused:
        return False


def _open_hop(w: Writes, *, chat_id: str, kind: str | tuple[str, ...], to_role: str, from_session: str | None = None,
              thread_ts: str | None = None) -> dict[str, Any] | None:
    """The latest hop of ``kind`` (one, or any of several) to ``to_role``
    that hasn't been answered."""
    kinds = (kind,) if isinstance(kind, str) else kind
    row = agent_tools_db.latest_unanswered_hop(w, rows.HOP_COLUMNS, chat_id, kinds, to_role, from_session, thread_ts)
    return rows.hop_view(row) if row else None
