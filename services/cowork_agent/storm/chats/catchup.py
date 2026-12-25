"""When a person last looked at a chat (v2).

``seen`` is the person's mark on a chat, ``{seen_at, seen_seq}``, the same
on every device. Setting it appends ``chat.seen``, so the person's other
open clients hear it.
"""

from __future__ import annotations

from typing import Any

from app.db.repositories import chat_sessions as chat_sessions_db, chats as chats_db
from services.cowork_agent.storm.chats import Chats
from services.cowork_agent.storm.engine import Writes


def seen(conn, chat_id: str) -> dict[str, Any] | None:
    row = chats_db.seen(conn, chat_id)
    return {"seen_at": row[0], "seen_seq": row[1]} if row else None


async def set_seen(chats: Chats, chat_id: str, *, seen_seq: int | None = None) -> dict[str, Any]:
    """The person looked at the chat now: up to the store's head, or up to
    ``seen_seq`` (what the client had shown). A mark never moves back: a
    slower device sending an older one keeps the newer."""
    await chats.chat(chat_id)

    def save(w: Writes) -> dict[str, Any]:
        head = chat_sessions_db.last_event_seq(w)[0]
        upto = head if seen_seq is None else min(seen_seq, head)
        current = seen(w, chat_id)
        if current is not None and current["seen_seq"] >= upto:
            return current
        chats_db.set_seen(w, chat_id, w.now, upto)
        mark = {"seen_at": w.now, "seen_seq": upto}
        w.append("chat.seen", {"id": chat_id, **mark}, chat_id=chat_id)
        return mark
    return await chats.engine.write(save)
