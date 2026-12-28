"""The SQL on messages and on the hops that carry them: ``messages``, ``hops``.

Plain functions that take the open connection, or a transaction's
``Writes``. Each runs one statement and hands back what SQLite gives; the
caller makes sense of the rows, and owns the transaction and the events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable, Sequence

if TYPE_CHECKING:
    import sqlite3

    from app.db.transaction import Writes

MESSAGE_COLUMNS = ("id, seq, chat_id, thread_ts, author_kind, author_id, author_session_id, text, reply_to, "
                   "client_id, extra, created_at")

#: SQL, true for a ``messages`` row aliased ``m`` that is shown: neither in a
#: deleted thread nor the timeline message that roots one (each a primary-key
#: lookup).
MESSAGE_SHOWN = ("NOT EXISTS (SELECT 1 FROM threads d WHERE d.chat_id = m.chat_id AND d.ts = m.thread_ts "
                 "AND d.deleted_at IS NOT NULL) AND NOT EXISTS (SELECT 1 FROM threads d WHERE d.chat_id = m.chat_id "
                 "AND d.ts = m.id AND d.deleted_at IS NOT NULL)")


def in_shown_thread(alias: str) -> str:
    """SQL, true for a row aliased ``alias`` (with ``chat_id``, ``thread_ts``) that isn't in a deleted thread."""
    return (f"NOT EXISTS (SELECT 1 FROM threads d WHERE d.chat_id = {alias}.chat_id AND d.ts = {alias}.thread_ts "
            "AND d.deleted_at IS NOT NULL)")


HOP_COLUMNS = ("id, seq, chat_id, thread_ts, kind, from_role, from_session, to_role, to_session, via, cause, "
               "message_ids, note, wake_id, state, created_at, delivered_at, answered_at")


def get(conn: sqlite3.Connection | Writes, message_id: str) -> tuple | None:
    return conn.execute(f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE id = ?", (message_id,)).fetchone()


def extra_and_asking_chat(conn: sqlite3.Connection | Writes, message_id: str) -> tuple | None:
    """A message's ``extra``, and the workspace chat of the owner's request
    that the brief of the thread it roots opened (None when there is none)."""
    return conn.execute("SELECT extra, (SELECT r.workspace_chat FROM hops h JOIN workspace_requests r ON r.id = h.id "
                        "WHERE h.chat_id = m.chat_id AND h.thread_ts = m.id AND h.kind = 'brief') "
                        "FROM messages m WHERE id = ?", (message_id,)).fetchone()


def place_of(conn: sqlite3.Connection | Writes, message_id: str) -> tuple | None:
    """``(chat_id, thread_ts)``."""
    return conn.execute("SELECT chat_id, thread_ts FROM messages WHERE id = ?", (message_id,)).fetchone()


def attachment_ids(conn: sqlite3.Connection | Writes, chat_id: str) -> sqlite3.Cursor:
    return conn.execute(
        "SELECT DISTINCT json_extract(j.value, '$.id') FROM messages m, json_each(m.extra, '$.attachments') j "
        "WHERE m.chat_id = ?", (chat_id,))


def add(conn: sqlite3.Connection | Writes, values: Sequence[Any]) -> None:
    """``values`` in the order of ``MESSAGE_COLUMNS``; ``extra`` is JSON text."""
    conn.execute(f"INSERT INTO messages ({MESSAGE_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, json(?), ?)",
                 values)


def set_extra(conn: sqlite3.Connection | Writes, message_id: str, extra: str) -> None:
    """``extra`` is JSON text."""
    conn.execute("UPDATE messages SET extra = json(?) WHERE id = ?", (extra, message_id))


def page(conn: sqlite3.Connection | Writes, *, chat_id: str, thread_ts: str | None, timeline: bool, after_seq: int,
         before_seq: int | None, limit: int, backwards: bool) -> list[tuple]:
    """Shown messages of the timeline or one thread by seq, the newest first when ``backwards``."""
    where = "thread_ts IS NULL" if timeline else "thread_ts = :thread"
    return conn.execute(
        f"SELECT {MESSAGE_COLUMNS} FROM messages m WHERE chat_id = :chat AND {where} AND seq > :after "
        f"AND (:before IS NULL OR seq < :before) AND {MESSAGE_SHOWN} ORDER BY seq {'DESC' if backwards else 'ASC'} "
        "LIMIT :limit",
        {"chat": chat_id, "thread": thread_ts, "after": after_seq, "before": before_seq, "limit": limit}).fetchall()


def latest(conn: sqlite3.Connection | Writes, chat_id: str, thread_ts: str | None, limit: int) -> list[tuple]:
    """The newest shown messages of a timeline or thread, the newest first."""
    return conn.execute(f"SELECT {MESSAGE_COLUMNS} FROM messages m WHERE chat_id = ? AND thread_ts IS ? "
                        f"AND {MESSAGE_SHOWN} ORDER BY seq DESC LIMIT ?", (chat_id, thread_ts, limit)).fetchall()


def search(conn: sqlite3.Connection | Writes, *, chat_id: str, thread_ts: str | None, words: Sequence[str],
           limit: int) -> list[tuple]:
    """Shown messages holding every one of ``words``, the newest first."""
    def like(word: str) -> str:
        return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    matches = " AND ".join(["m.text LIKE ? ESCAPE '\\'"] * len(words))
    scope = "AND m.thread_ts = ?" if thread_ts else ""
    return conn.execute(f"SELECT {MESSAGE_COLUMNS} FROM messages m WHERE m.chat_id = ? {scope} AND {matches} "
                        f"AND {MESSAGE_SHOWN} ORDER BY seq DESC LIMIT ?",
                        (chat_id, *([thread_ts] if thread_ts else []), *map(like, words), limit)).fetchall()


def last_in_turn(conn: sqlite3.Connection | Writes, session_id: str, turn_id: str) -> tuple | None:
    """``(id, seq, extra)`` of the agent's latest message since the turn started."""
    return conn.execute(
        "SELECT m.id, m.seq, m.extra FROM messages m JOIN turns t ON t.id = ? WHERE m.author_session_id = ? "
        "AND m.author_kind = 'agent' AND m.created_at >= t.started_at ORDER BY m.seq DESC LIMIT 1",
        (turn_id, session_id)).fetchone()


def add_hop(conn: sqlite3.Connection | Writes, values: Sequence[Any]) -> None:
    """``values`` in the order of ``HOP_COLUMNS`` up to ``created_at``; ``via`` and ``message_ids`` are JSON text."""
    conn.execute(f"INSERT INTO hops ({HOP_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, json(?), ?, json(?), ?, ?, ?, "
                 "?, NULL, NULL)", values)


def hops_taken(conn: sqlite3.Connection | Writes, sender: str, receiver: str) -> list[tuple]:
    """``(id,)`` of each hop delivered from session ``sender`` to ``receiver`` and not answered."""
    return conn.execute("SELECT id FROM hops WHERE from_session = ? AND to_session = ? "
                        "AND state = 'delivered'", (sender, receiver)).fetchall()


def set_hop_state(conn: sqlite3.Connection | Writes, hop_id: str, state: str, at: str,
                  allowed: Sequence[str]) -> tuple | None:
    """Move a hop on from one of the ``allowed`` states; ``(chat_id, thread_ts)`` when it moved."""
    column = {"delivered": "delivered_at", "answered": "answered_at"}[state]
    return conn.execute(
        f"UPDATE hops SET state = ?, {column} = ? WHERE id = ? AND state IN ({', '.join('?' * len(allowed))}) "
        "RETURNING chat_id, thread_ts", (state, at, hop_id, *allowed)).fetchone()


def page_hops(conn: sqlite3.Connection | Writes, *, chat_id: str, thread_ts: str | None, after_seq: int,
              before_seq: int | None, limit: int, backwards: bool) -> list[tuple]:
    """The chat's shown hops, its sessions' and those its hops caused, by seq, the newest first when ``backwards``."""
    return conn.execute(
        f"SELECT {HOP_COLUMNS} FROM hops h WHERE (chat_id = :chat OR from_session IN (SELECT id FROM "
        "sessions WHERE chat_id = :chat) OR to_session IN (SELECT id FROM sessions WHERE chat_id = :chat) "
        "OR cause IN (SELECT id FROM hops WHERE chat_id = :chat)) "
        f"AND (:thread IS NULL OR thread_ts = :thread) AND {in_shown_thread('h')} "
        "AND seq > :after AND (:before IS NULL OR seq < :before) "
        f"ORDER BY seq {'DESC' if backwards else 'ASC'} "
        "LIMIT :limit", {"chat": chat_id, "thread": thread_ts, "after": after_seq, "before": before_seq,
                         "limit": limit}).fetchall()


def unanswered_question(conn: sqlite3.Connection | Writes, from_session: str | None) -> tuple | None:
    """The note of the first question the session asked that has no answer yet."""
    return conn.execute("SELECT note FROM hops WHERE from_session = ? AND kind = 'ask' AND state <> 'answered' "
                        "ORDER BY seq LIMIT 1", (from_session,)).fetchone()


def owner_words_in_threads_since(conn: sqlite3.Connection | Writes, chat_id: str, since: str) -> sqlite3.Cursor:
    """``(ts, title, text, created_at)`` of each message the owner wrote in a thread of the chat."""
    return conn.execute(
        "SELECT m.thread_ts, th.title, m.text, m.created_at FROM messages m JOIN threads th "
        "ON th.chat_id = m.chat_id AND th.ts = m.thread_ts WHERE m.chat_id = ? AND m.author_kind = 'owner' "
        "AND m.created_at >= ?", (chat_id, since))


def text_in_chat(conn: sqlite3.Connection | Writes, message_id: str, chat_id: str) -> tuple | None:
    return conn.execute("SELECT text FROM messages WHERE id = ? AND chat_id = ?", (message_id, chat_id)).fetchone()


def last_agent_texts(conn: sqlite3.Connection | Writes, chat_id: str, ts: str, limit: int) -> list[tuple]:
    """The texts of the agents' last messages in the thread, newest first."""
    return conn.execute(
        "SELECT text FROM messages WHERE chat_id = ? AND thread_ts = ? AND author_kind = 'agent' "
        "ORDER BY seq DESC LIMIT ?", (chat_id, ts, limit)).fetchall()


def attachment_ids_of_thread(conn: sqlite3.Connection | Writes, chat_id: str, ts: str) -> list[tuple]:
    """The ids the thread's messages and its root name; one can be NULL."""
    return conn.execute(
        "SELECT DISTINCT json_extract(j.value, '$.id') FROM messages m, json_each(m.extra, '$.attachments') "
        "j WHERE m.chat_id = ? AND (m.thread_ts = ? OR m.id = ?)", (chat_id, ts, ts)).fetchall()


def delete_of_thread(conn: Writes, chat_id: str, ts: str) -> None:
    """The thread's messages and its root."""
    conn.execute("DELETE FROM messages WHERE chat_id = ? AND (thread_ts = ? OR id = ?)", (chat_id, ts, ts))


def delete_hops_of_thread(conn: Writes, chat_id: str, ts: str, session_ids: Sequence[str]) -> None:
    """The hops in the thread, and those from or to one of its sessions."""
    marks = ", ".join("?" * len(session_ids)) or "NULL"
    conn.execute(f"DELETE FROM hops WHERE (chat_id = ? AND thread_ts = ?) OR from_session IN ({marks}) OR to_session "
                 f"IN ({marks})", (chat_id, ts, *session_ids, *session_ids))


def message_of_client(conn: sqlite3.Connection | Writes, chat_id: str, client_id: str) -> tuple | None:
    """The chat's message stored for a client's id."""
    return conn.execute(f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND client_id = ?",
                        (chat_id, client_id)).fetchone()


def set_message_persona(w: Writes, message_id: str, persona_json: str) -> None:
    w.execute("UPDATE messages SET extra = json_set(extra, '$.persona', json(?)) WHERE id = ?",
              (persona_json, message_id))


def set_message_started_by(w: Writes, message_id: str, session_id: str) -> None:
    """The root of a thread names the chat of the session it was started for."""
    w.execute("UPDATE messages SET extra = json_set(extra, '$.started_by', json_object('chat_id', "
              "(SELECT chat_id FROM sessions WHERE id = ?))) WHERE id = ?", (session_id, message_id))


def hop_of_wake(conn: sqlite3.Connection | Writes, wake_id: str) -> tuple | None:
    """``(1,)`` when a hop carries this wake."""
    return conn.execute("SELECT 1 FROM hops WHERE wake_id = ?", (wake_id,)).fetchone()


def projects_reached_by(conn: sqlite3.Connection | Writes, cause: str) -> sqlite3.Cursor:
    """``(project_name,)`` of the chat of each hop with this cause."""
    return conn.execute("SELECT c.project_name FROM hops h JOIN chats c ON c.id = h.chat_id "
                        "WHERE h.cause = ?", (cause,))


# ── prompt_requests: plain chat's messages, one row per client_id ────────────

def prompt_request_exists(conn: sqlite3.Connection | Writes, client_id: str) -> tuple | None:
    return conn.execute("SELECT 1 FROM prompt_requests WHERE client_id = ?", (client_id,)).fetchone()


def add_prompt_request(w: Writes, client_id: str, session_id: str, wake_id: str, request_sha256: str,
                       now: str) -> None:
    w.execute("INSERT INTO prompt_requests (client_id, session_id, wake_id, request_sha256, created_at) "
              "VALUES (?, ?, ?, ?, ?)", (client_id, session_id, wake_id, request_sha256, now))


def prompt_request(conn: sqlite3.Connection | Writes, client_id: str) -> tuple | None:
    """``(session_id, wake_id, request_sha256)``."""
    return conn.execute(
        "SELECT session_id, wake_id, request_sha256 FROM prompt_requests WHERE client_id = ?",
        (client_id,)).fetchone()


def owner_messages_since(conn: sqlite3.Connection | Writes, chat_id: str, since: str) -> sqlite3.Cursor:
    """The person's messages in the chat, on the timeline and in its threads."""
    return conn.execute(
        f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND author_kind = 'owner' "
        "AND created_at >= ? ORDER BY seq", (chat_id, since))


def session_wrote_between(conn: sqlite3.Connection | Writes, session_id: str, chat_id: str, since: int,
                          through: int) -> tuple | None:
    return conn.execute("SELECT 1 FROM messages WHERE author_session_id = ? AND chat_id = ? AND seq > ? AND seq <= ? "
                        "LIMIT 1", (session_id, chat_id, since, through)).fetchone()


def replies_between(conn: sqlite3.Connection | Writes, session_id: str, thread_ts: str | None, since: int,
                    through: int) -> sqlite3.Cursor:
    """The texts the session's agent wrote in the thread."""
    return conn.execute(
        "SELECT text FROM messages WHERE author_session_id = ? AND author_kind = 'agent' AND thread_ts IS ? "
        "AND seq > ? AND seq <= ? ORDER BY seq", (session_id, thread_ts, since, through))


def last_timeline_post_between(conn: sqlite3.Connection | Writes, session_id: str, chat_id: str, since: int,
                               through: int) -> tuple | None:
    return conn.execute("SELECT text FROM messages WHERE author_session_id = ? AND chat_id = ? AND thread_ts IS "
                        "NULL AND seq > ? AND seq <= ? ORDER BY seq DESC LIMIT 1",
                        (session_id, chat_id, since, through)).fetchone()


def first_owner_message(conn: sqlite3.Connection | Writes, chat_id: str, thread_ts: str | None) -> sqlite3.Cursor:
    return conn.execute("SELECT id FROM messages WHERE chat_id = ? AND thread_ts IS ? AND "
                        "author_kind = 'owner' ORDER BY seq LIMIT 1", (chat_id, thread_ts))


def newest_owner_message_of(conn: sqlite3.Connection | Writes, message_ids: Sequence[str]) -> tuple | None:
    """The id and text of the newest of ``message_ids`` that the person wrote."""
    return conn.execute(f"SELECT id, text FROM messages WHERE id IN ({', '.join('?' * len(message_ids))}) AND "
                        "author_kind = 'owner' ORDER BY seq DESC LIMIT 1", message_ids).fetchone()


def redirect_hops(conn: sqlite3.Connection, wake_ids: Iterable[str], *, old: str, new: str) -> None:
    """The hops those wakes carry to session ``old`` now lead to ``new``."""
    conn.executemany("UPDATE hops SET to_session = ? WHERE wake_id = ? AND to_session = ?",
                     [(new, wid, old) for wid in wake_ids])


def open_asks_of_sessions(conn: sqlite3.Connection | Writes, session_ids: Sequence[str]) -> sqlite3.Cursor:
    """The asks to or from any of the sessions that aren't answered."""
    marks = ", ".join("?" * len(session_ids))
    return conn.execute(
        f"SELECT id, thread_ts, from_role, to_role, note, created_at, state FROM hops WHERE kind = 'ask' "
        f"AND state <> 'answered' AND (to_session IN ({marks}) OR from_session IN ({marks})) ORDER BY seq",
        (*session_ids, *session_ids))


def open_ask_from(conn: sqlite3.Connection | Writes, session_id: str) -> tuple | None:
    return conn.execute("SELECT 1 FROM hops WHERE from_session = ? AND kind = 'ask' AND state <> 'answered' LIMIT 1",
                        (session_id,)).fetchone()


def first_brief(conn: sqlite3.Connection | Writes, chat_id: str, thread_ts: str) -> tuple | None:
    return conn.execute("SELECT note FROM hops WHERE chat_id = ? AND thread_ts = ? AND kind = 'brief' "
                        "ORDER BY seq LIMIT 1", (chat_id, thread_ts)).fetchone()


def sent_hops_taken_by_turns(conn: sqlite3.Connection | Writes, turn_ids: Sequence[str]) -> list[tuple]:
    """The hops still ``sent`` whose wakes the turns took."""
    marks = ", ".join("?" * len(turn_ids))
    return conn.execute(
        f"SELECT h.id FROM hops h JOIN wakes k ON k.id = h.wake_id WHERE k.turn_id IN ({marks}) "
        "AND h.state = 'sent'", turn_ids).fetchall()


def open_workspace_asks_of(conn: sqlite3.Connection | Writes, hop_ids: Sequence[str]) -> list[tuple]:
    """Those of ``hop_ids`` that ask the workspace coordinator and aren't answered."""
    marks = ", ".join("?" * len(hop_ids))
    return conn.execute(f"SELECT id FROM hops WHERE id IN ({marks}) AND kind = 'ask' "
                        "AND to_role = 'workspace-coordinator' AND state <> 'answered'",
                        hop_ids).fetchall()


def hop_seq(conn: sqlite3.Connection | Writes, hop_id: str) -> tuple | None:
    return conn.execute("SELECT seq FROM hops WHERE id = ?", (hop_id,)).fetchone()


def threads_sent_to_between(conn: sqlite3.Connection | Writes, session_id: str, since: int,
                            through: int) -> sqlite3.Cursor:
    """The threads the session briefed, messaged or answered."""
    return conn.execute(
        "SELECT DISTINCT thread_ts FROM hops WHERE from_session = ? AND to_role = 'thread' AND kind IN "
        "('brief', 'relay', 'answer') AND thread_ts IS NOT NULL AND seq > ? AND seq <= ? ORDER BY seq",
        (session_id, since, through))


def messages_of_downward_hop(conn: sqlite3.Connection | Writes, hop_id: str) -> tuple | None:
    """The messages a brief, relay or answer cites."""
    return conn.execute("SELECT message_ids FROM hops WHERE id = ? AND kind IN ('brief', 'relay', 'answer')",
                        (hop_id,)).fetchone()


def latest_hop_down_of(conn: sqlite3.Connection | Writes, hop_ids: Sequence[str]) -> tuple | None:
    """The latest of ``hop_ids`` that briefed, messaged or answered a thread."""
    marks = ", ".join("?" * len(hop_ids))
    return conn.execute(f"SELECT id FROM hops WHERE id IN ({marks}) AND to_role = 'thread' "
                        "AND kind IN ('brief', 'relay', 'answer') ORDER BY seq DESC LIMIT 1", hop_ids).fetchone()
