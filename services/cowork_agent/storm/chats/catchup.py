"""What a person catching up on a chat reads (v2): what happened in its
threads and when, and when they last looked.

* ``thread_events``: a thread's stored events (or every thread's in a
  chat), oldest first, paged by seq or read from a time on: its state
  changes (``thread`` events carrying ``state``), turns starting and
  ending, files shared, git state read, worktree kept or removed, asks
  opened and decided, and any thread-scoped event a later build adds
  (a steer, an interrupt, a stop): only the families that are a turn's
  inner steps or chatter are left out (``LEFT_OUT``), so a new kind needs
  no change here. Each is ``{seq, at, type, thread_ts, data}``, with
  ``state`` alongside when the event set one.
* ``seen``: the person's mark on a chat, ``{seen_at, seen_seq}``, the same
  on every device. Setting it appends ``chat.seen``, so the person's other
  open clients hear it.
"""

from __future__ import annotations

from typing import Any

from services.cowork_agent.storm.chats import Chats
from services.cowork_agent.storm.engine import Writes

def seen(conn, chat_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT seen_at, seen_seq FROM chat_seen WHERE chat_id = ?", (chat_id,)).fetchone()
    return {"seen_at": row[0], "seen_seq": row[1]} if row else None


async def set_seen(chats: Chats, chat_id: str, *, seen_seq: int | None = None) -> dict[str, Any]:
    """The person looked at the chat now: up to the store's head, or up to
    ``seen_seq`` (what the client had shown). A mark never moves back: a
    slower device sending an older one keeps the newer."""
    await chats.chat(chat_id)

    def save(w: Writes) -> dict[str, Any]:
        head = w.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
        upto = head if seen_seq is None else min(seen_seq, head)
        current = seen(w, chat_id)
        if current is not None and current["seen_seq"] >= upto:
            return current
        w.execute("INSERT INTO chat_seen (chat_id, seen_at, seen_seq) VALUES (?, ?, ?) ON CONFLICT (chat_id) DO "
                  "UPDATE SET seen_at = excluded.seen_at, seen_seq = excluded.seen_seq", (chat_id, w.now, upto))
        mark = {"seen_at": w.now, "seen_seq": upto}
        w.append("chat.seen", {"id": chat_id, **mark}, chat_id=chat_id)
        return mark
    return await chats.engine.write(save)
