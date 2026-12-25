"""Reading the state log back as frames (design ch 09 §4, §6): a
reconnect's replay and ``GET /api/chat/events``.

Pages are filtered by chat and session in SQL. A turn the replay meets
mid-way (its start is before the first page that folds it) is first folded
from its own earlier events, one query for every such turn on a page, so its
blocks get the same ids, order, content and places as they did live. A turn
counts as met only through an event the presenter folds: one met first
through anything else (a ``turn.stopped``, a ``run.finished``) is folded
when its next folded event comes, however the pages fall.
"""

from __future__ import annotations

import sqlite3

from app.db.repositories import chat_sessions as chat_sessions_db, threads as threads_db
from services.cowork_agent.storm.store import Store, StoredEvent
from services.cowork_agent.storm.store.db import event_from_row
from services.cowork_agent.storm.store.retention import RETENTION_S
from services.cowork_agent.storm.stream.frames import Filter, Frame, Point
from services.cowork_agent.storm.stream.presenter import TURN_EVENTS
from services.cowork_agent.storm.stream.turns import Turns
from services.timestamps import parse_ts

#: Events read per page (ch 17 §1: lists take 1..500).
PAGE_LIMIT = 500


async def read_page(store: Store, filter: Filter, *, after: int = 0, before: int | None = None,
                    limit: int = PAGE_LIMIT, newest: bool = False) -> list[StoredEvent]:
    """Stored events after ``after`` (and before ``before``) that the
    filter's chat and session allow, in seq order. ``newest``: the last
    ``limit`` of them rather than the first."""
    def query(conn: sqlite3.Connection) -> list[StoredEvent]:
        rows = chat_sessions_db.event_page(conn, after=after, before=before, chat=filter.chat, session=filter.session,
                                           limit=limit, newest=newest)
        events = [event_from_row(r) for r in rows]
        return events[::-1] if newest else events
    return await store.read(query)


#: What a deleted thread's turns did, which its purge keeps (``chats.deletion``,
#: ``KEPT_EVENT_FAMILIES``) and no read shows while the thread is deleted.
_HIDDEN_WHEN_DELETED = ("step.", "turn.", "run.")


async def visible(store: Store, events: list[StoredEvent]) -> list[StoredEvent]:
    """``events`` without a deleted thread's step, turn and run events; applied after paging, so seq paging holds."""
    candidates = [e for e in events if e.type.startswith(_HIDDEN_WHEN_DELETED) and e.chat_id
                  and (e.thread_ts or e.session_id)]
    if not candidates:
        return events

    def query(conn: sqlite3.Connection) -> tuple[set, set]:
        threads = {(c, t) for c, t in threads_db.deleted_threads(conn)}
        if not threads:
            return set(), set()
        sessions = {s for (s,) in chat_sessions_db.sessions_of_deleted_threads(conn)}
        return threads, sessions
    threads, sessions = await store.read(query)
    if not threads:
        return events
    return [e for e in events if not (e.type.startswith(_HIDDEN_WHEN_DELETED)
                                       and ((e.chat_id, e.thread_ts) in threads or e.session_id in sessions))]


async def stale_point(store: Store, seq: int, *, now: float) -> tuple[str, int] | None:
    """Why a resume after ``seq`` can't be served, and the store's head to
    resume from once the client has reloaded: ``ahead`` (a point this store
    never reached: it was replaced) or ``retention`` (older than what is
    kept, or pruned already). None when the store has everything after it."""
    head = await store.head()
    if seq > head:
        return "ahead", head
    if seq == head:
        return None

    def reached(conn: sqlite3.Connection) -> str | None:
        """When the store reached the point; None when what it held there
        was pruned. Seqs are never reused, so a point with no event kept at
        or before it lost its own event, unless it is the store's start and
        the store's first event is still there (then its time stands for
        the point's)."""
        row = chat_sessions_db.time_of_last_event_up_to(conn, seq)
        if row is None:
            row = chat_sessions_db.time_of_first_event(conn)
        return row[0] if row else None
    ts = await store.read(reached)
    if ts is None or parse_ts(ts).timestamp() < now - RETENTION_S:
        return "retention", head
    return None


class Replay:
    """Frames for pages of stored events, read in order."""

    def __init__(self, store: Store, filter: Filter) -> None:
        self._store = store
        self._filter = filter
        self._turns = Turns()
        self._met: set[str] = set()

    async def frames(self, events: list[StoredEvent], *, after: Point | None = None) -> list[Frame]:
        """The page's frames the filter wants, less those ``after`` covers."""
        await self._fold_earlier(events)
        frames = [f for event in events for f in self._turns.apply(event)]
        return [f for f in frames if self._filter.matches(f) and (after is None or not after.covers(f))]

    async def _fold_earlier(self, events: list[StoredEvent]) -> None:
        """Fold, silently, the earlier events of every turn this page meets
        mid-way."""
        met = {e.turn_id for e in events if e.turn_id and e.type in TURN_EVENTS}
        mid_way = met - self._met - {e.turn_id for e in events if e.type == "turn.started"}
        self._met |= met
        if not mid_way:
            return
        first, turns = events[0].seq, sorted(mid_way)

        def query(conn: sqlite3.Connection) -> list[StoredEvent]:
            return [event_from_row(r) for r in chat_sessions_db.events_of_turns_before(conn, turns, first)]
        for event in await self._store.read(query):
            self._turns.apply(event)
