"""A coordinator's tools for its threads: start, message, stop, continue, set up, resolve and name them."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Mapping

from app.db.repositories import messages as messages_db, sessions as sessions_db, turns as turns_db
from app.services.chats.messages import attachments, envelope
from app.services.chats import requests, rows
from app.services.agent_tools import args as a
from app.services.agent_tools.calls import CommsError, ToolCall
from app.services.agent_tools.hops import _handoff, _open_hop, _receipt, _running_turn, _steers
from app.services.agent_tools.scope import _cited, founders_own, _thread
from app.services.agent_tools.definitions import (
    ID_MAX,
    LABEL_MAX,
    LINE_MAX,
    MAX_CITED,
    SHORT_LINE_MAX,
    TITLE_MAX,
    WORD_MAX,
)
from app.services.engine import WouldStopRuns, Writes
from app.services.presets import Intelligence
from app.db.repositories import FOUNDER, goals, ledger, results, tasks

log = logging.getLogger(__name__)

#: How a coordinator's follow-up meets a thread's running turn: the wake's
#: ``delivery`` (None waits for the next turn; ``add`` joins the running one
#: where the runtime steers, else waits; ``now`` interrupts it first). An
#: answer to the thread's open ask is steered unless the coordinator chose.
THREAD_DELIVERY = {"next": None, "steer": "add", "interrupt": "now"}
#: The thread-scoped event a coordinator's steer, interrupt or stop leaves.
CONTROL_EVENT = "thread.control"
#: Who a coordinator's stop is recorded as (``turn.stopped {by}``).
STOPPED_BY = "coordinator"


def _owner_turn_guard(turn: Mapping[str, Any] | None, cited: list[Mapping[str, Any]], action: str) -> None:
    """The owner's word wins over a coordinator's: a turn the owner's own
    message started is interrupted or stopped only for a newer owner message."""
    if turn is None or turn["origin"] != "person":
        return
    if any(m["author_kind"] == "owner" and (m.get("created_at") or "") > turn["started_at"] for m in cited):
        return
    raise CommsError("owner_turn", f"The thread is working on the owner's own message. You can steer it "
                                   f"(delivery steer); {action} it only when you cite a newer owner message in "
                                   "context_message_ids.")


def _control(w: Writes, t: ToolCall, thread: Mapping[str, Any], *, action: str, reason: str | None,
             turn_id: str | None, say: str | None) -> None:
    """Record a coordinator's steer, interrupt or stop on the thread: a
    thread-scoped event, and (``say``) a line on the thread for the owner."""
    w.append(CONTROL_EVENT, {"action": action, "by": t.caller.role, "by_session": t.caller.session_id,
                             **({"reason": reason} if reason else {})},
             chat_id=t.caller.chat_id, session_id=thread["session_id"], thread_ts=thread["ts"], turn_id=turn_id)
    if say:
        rows.add_message(w, chat_id=t.caller.chat_id, thread_ts=thread["ts"], author_kind="system", author_id="xo",
                         text=say)


def _interrupted_this_turn(conn, session_id: str, turn_id: str) -> bool:
    return turns_db.interrupted_in_turn(conn, session_id, turn_id, CONTROL_EVENT)


def _images(folder: Path, messages: list[Mapping[str, Any]]) -> tuple[str, ...]:
    """The images the owner's ``messages`` carry, for the thread that works
    on them (a coordinator gets their paths only)."""
    return attachments.image_paths(folder, [f for m in messages for f in m["extra"].get("attachments") or ()])


def _goal(w: Writes, t: ToolCall, goal_id: str) -> goals.Goal:
    """A live goal of the caller's chat."""
    goal = goals.get(w, goal_id)
    if goal is None or goal.chat_id != t.caller.chat_id:
        raise CommsError("no_such_goal", f"There is no goal {goal_id!r} in this chat.")
    if goal.state in goals.FINAL:
        raise CommsError("goal_ended", f"Goal {goal_id} is {goal.state}; set a new goal for new work.")
    return goal


async def create_task(t: ToolCall) -> dict[str, Any]:
    """A task and its thread, in one transaction: the thread's session, its
    brief hop and wake, and the task record (``instructions`` is the brief),
    anchored on a message of this chat's timeline. Anchored on the founder's
    own message, the task is the founder's, citing it; on any other (the
    coordinator's own post, a forwarded copy, a job's line) it is asked by
    the coordinator. A retried call returns the task the first one made and
    starts nothing."""
    chats, caller = t.chats, t.caller
    anchor_id = a.text(t.args, "message_id")
    title = a.text(t.args, "title", limit=TITLE_MAX)
    instructions = a.text(t.args, "instructions")
    extra_ids = [m for m in a.ids(t.args, "context_message_ids", limit=MAX_CITED) if m != anchor_id]
    ack = a.text(t.args, "ack", required=False, limit=LINE_MAX)
    project_ack = a.text(t.args, "project_ack", required=False, limit=SHORT_LINE_MAX)
    chosen = Intelligence(a.text(t.args, "model", required=False, limit=WORD_MAX), a.effort(t.args))
    agent = a.text(t.args, "agent", required=False, limit=WORD_MAX)
    goal_id = a.text(t.args, "goal_id", required=False, limit=ID_MAX)
    named = a.text(t.args, "persona", required=False, limit=ID_MAX)
    key = ledger.request_key("create_task", caller.session_id, dict(t.args))
    chat = await chats.chat(caller.chat_id)

    done = await t.engine.store.read(lambda conn: tasks.by_key(conn, key))
    if done is not None:
        return await t.write(lambda w: _repeated(w, done))

    def anchored(conn) -> dict[str, Any] | None:
        message = rows.get_message(conn, anchor_id)
        if message is None or message["chat_id"] != chat["id"] or message["thread_ts"] is not None:
            raise CommsError("no_such_message", f"{anchor_id!r} is not a message on this chat's timeline.")
        if rows.get_thread(conn, chat["id"], anchor_id) is not None:
            raise CommsError("thread_exists", f"Message {anchor_id} already has a thread; send it a follow-up with "
                                              "message_thread.")
        return message
    anchor = await t.engine.store.read(anchored)
    persona = await chats.persona(chat, named) if named else None

    def also(w: Writes, thread_session: str, note: str | None) -> dict[str, Any]:
        goal = _goal(w, t, goal_id) if goal_id else None
        cited = _cited(w, t, extra_ids)
        if project_ack:
            rows.add_message(w, chat_id=chat["id"], author_kind="agent", author_id=caller.role,
                             author_session_id=caller.session_id, text=project_ack)
        if ack:
            rows.add_message(w, chat_id=chat["id"], thread_ts=anchor_id, author_kind="agent", author_id=caller.role,
                             author_session_id=caller.session_id, text=ack)
        via = [*(anchor["extra"].get("forwarded_from") or {}).get("via", []), "project"]
        hop_id = rows.new_id("hop")
        rows.add_hop(w, hop_id=hop_id, chat_id=chat["id"], thread_ts=anchor_id, kind="brief",
                     from_role=caller.role, from_session=caller.session_id, to_role="thread",
                     to_session=thread_session, via=via, cause=caller.decision or anchor_id,
                     message_ids=[anchor_id, *(m["id"] for m in cited)], note=instructions,
                     wake_id=f"deleg:{hop_id}")
        # One wake, so the brief and the owner's message reach the thread in one turn (D34).
        folder = attachments.chat_folder(chat)
        brief = envelope.relay(sender_role=caller.role, sender_session=caller.session_id, cited=cited,
                               note=instructions, reason="spawn", now=w.now, hop=hop_id, folder=folder)
        first = envelope.wake(reason="mention", chat=chat, trigger=anchor, now=w.now, role="initiator")
        _handoff(w, thread_session, hop_id, f"{brief}\n\n{first}", "spawn", _images(folder, [anchor, *cited]))
        task, _made = tasks.create(w, chat_id=chat["id"], thread_ts=anchor_id, title=title, instructions=instructions,
                                   asked_by=FOUNDER if founders_own(anchor) else caller.session_id,
                                   by=caller.session_id, request_key=key, goal_id=goal.id if goal else None)
        for request in requests.for_call(w, caller.session_id, [anchor_id, *(m["id"] for m in cited)]):
            requests.link(w, request["id"], chat["id"], anchor_id)
        return t.record(w, {"task_id": task.id, "thread_id": anchor_id, "session_id": thread_session,
                            "hop_id": hop_id, **({"note": note} if note else {})}, task_id=task.id)

    def started_by(w: Writes) -> None:      # on the root before the thread's row, so its first event has it too
        messages_db.set_message_started_by(w, anchor_id, caller.acting_for)
    # An agent's wrong choice is refused with the choices; a decision model's falls back (D12).
    return await chats.start_thread(chat, anchor_id, title, chosen, also, refuse_wrong=caller.decision is None,
                                    unchosen=caller.unchosen, agent=agent, persona=persona,
                                    root=started_by if caller.acting_for else None)


def _repeated(w: Writes, task: tasks.Task) -> dict[str, Any]:
    """What a retried ``create_task`` gets: the task the first call made."""
    thread = rows.get_thread(w, task.chat_id, task.thread_ts)
    return {"task_id": task.id, "thread_id": task.thread_ts, "session_id": thread["session_id"] if thread else None,
            "repeated": True}


async def message_thread(t: ToolCall) -> dict[str, Any]:
    """A follow-up to one of the coordinator's threads: it reopens a resolved
    thread and its task (a new round), and answers the thread's own open
    question to it (steered by default), or accepts it as the round's result."""
    caller = t.caller
    thread_id = a.text(t.args, "thread_id")
    message_ids = a.ids(t.args, "context_message_ids", limit=MAX_CITED)
    note = a.text(t.args, "note", required=False)
    chosen = a.choice(t.args, "delivery", tuple(THREAD_DELIVERY))
    accept = a.flag(t.args, "accept_as_result", default=False)
    confirm = _count(t.args, "confirm_stop_runs")
    if not message_ids and not note:
        raise CommsError("empty_relay", "Pass the owner's message in context_message_ids, a note, or both.")
    session_id, agent = await t.engine.store.read(lambda conn: _session_of(conn, t, thread_id))
    if chosen == "interrupt":
        try:
            t.engine.refuses_now(session_id, confirm)
        except WouldStopRuns as exc:
            raise CommsError("would_stop_runs", f"Interrupting stops the thread's {exc.count} background "
                                                f"task(s) (sub-agents or shells). Call again with "
                                                f"confirm_stop_runs {exc.count} to go ahead, or use delivery "
                                                "steer.") from None
    steers = await _steers(t, session_id)
    model = await t.model_of(session_id, agent) if accept else None

    def fn(w: Writes) -> dict[str, Any]:
        thread = _thread(w, t, thread_id)
        cited = _cited(w, t, message_ids)
        # The thread's open question to its coordinator (its ask; a relay from before the upgrade).
        question = _open_hop(w, chat_id=caller.chat_id, kind=("relay", "ask"), to_role="project-coordinator",
                             from_session=thread["session_id"], thread_ts=thread_id)
        task = tasks.of_thread(w, caller.chat_id, thread_id)
        accepted = _accept(w, t, thread, question, task, agent, model) if accept else None
        if accepted is None and task is not None and task.state != "open":
            tasks.move(w, task, state="open", actor=caller.session_id)
            for request in requests.of_thread(w, caller.chat_id, thread_id, states=("stopped",)):
                requests.move(w, request, state="open", outcome=None)
        picked = chosen or ("steer" if question else "next")
        delivery = THREAD_DELIVERY[picked]
        turn = _running_turn(w, thread["session_id"]) if delivery else None
        if delivery == "now" and turn is not None:
            _owner_turn_guard(turn, cited, "interrupt")
            if _interrupted_this_turn(w, thread["session_id"], turn["id"]):
                raise CommsError("already_interrupted", "You interrupted this turn already; steer it, or wait "
                                                        "for it to end (delivery next).")
        if delivery and turn is not None:
            past = "interrupted" if delivery == "now" else "steered"
            _control(w, t, thread, action=picked, reason=None, turn_id=turn["id"],
                     say=f"The project coordinator {past} this thread's running turn." if delivery == "now" else None)
            log.info("storm comms: %s %s thread %s", caller.session_id, past, thread_id)
        reopened = thread["state"] == "resolved"
        kind = "answer" if question else "relay"
        hop_id = rows.new_id("hop")
        rows.add_hop(w, hop_id=hop_id, chat_id=caller.chat_id, thread_ts=thread_id, kind=kind,
                     from_role=caller.role, from_session=caller.session_id, to_role="thread",
                     to_session=thread["session_id"], via=["project"],
                     cause=caller.decision or (question["id"] if question else (cited[0]["id"] if cited else None)),
                     message_ids=[m["id"] for m in cited], note=note, wake_id=f"deleg:{hop_id}")
        if question:
            rows.set_hop_state(w, question["id"], "answered")
        for request in requests.for_call(w, caller.session_id, [m["id"] for m in cited]):
            requests.link(w, request["id"], caller.chat_id, thread_id)
        folder = attachments.chat_folder(rows.get_chat(w, caller.chat_id))
        _handoff(w, thread["session_id"], hop_id, envelope.relay(
            sender_role=caller.role, sender_session=caller.session_id, cited=cited, note=note, reason=kind,
            now=w.now, hop=hop_id, folder=folder, system_note=ACCEPTED.format(**accepted) if accepted else None),
            kind, _images(folder, cited), delivery=delivery, confirmed_runs=confirm if delivery == "now" else None)
        if reopened:        # after the wake: the reopen's thread event then says it waits on it, not stalled
            rows.update_thread(w, caller.chat_id, thread_id, resolved_at=None)
        return {"delivered": True, "thread_id": thread_id, "reopened": reopened, "hop_id": hop_id,
                "receipt": _receipt(w, f"deleg:{hop_id}", steers=steers), **(accepted or {}),
                **({"delivery": picked, "turn_running": turn is not None} if delivery else {})}
    return await t.write(fn)


#: What the thread is told when its coordinator accepts its ask as its result.
ACCEPTED = ("Your coordinator accepted your ask as round {round} of your task's result ({result_id}). Your task is "
            "done; don't submit it again.")


def _session_of(conn, t: ToolCall, thread_id: str) -> tuple[str, str]:
    """The session of one of the coordinator's threads, and its agent."""
    session_id = _thread(conn, t, thread_id)["session_id"]
    return session_id, sessions_db.agent_row(conn, session_id)[0]


def _accept(w: Writes, t: ToolCall, thread: Mapping[str, Any], question: Mapping[str, Any] | None,
            task: tasks.Task | None, agent: str, model: str) -> dict[str, Any]:
    """Record the thread's open ask as its round's result, authored by the thread, and move its task to done."""
    if question is None or question["kind"] != "ask":
        raise CommsError("no_open_ask", f"Thread {thread['ts']} has no open ask to accept as its result.")
    if task is None or task.state != "open":
        raise CommsError("task_not_open", f"Thread {thread['ts']}'s task isn't open"
                                          f"{f' (it is {task.state})' if task else ''}: there is no round to close.")
    session_id = thread["session_id"]
    cost = turns_db.session_cost(w, session_id)
    result, _made = results.create(w, task, submitted_by=session_id, agent=agent, model=model,
                                   summary=question["note"], artifacts=[], cost_usd=cost,
                                   request_key=ledger.request_key("accept_as_result", question["id"]))
    task = tasks.move(w, task, state="done", actor=t.caller.session_id)
    if _made:
        requests.for_thread(w, chat_id=thread["chat_id"], thread=thread, what="done", cause=result.id,
                            note=question["note"] or "", state="done", states=("open", "stopped"))
    return {"result_id": result.id, "round": tasks.round_of(w, task, result.id)}


async def stop_thread(t: ToolCall) -> dict[str, Any]:
    """Stop one of the coordinator's threads: its running turn and sub-agents
    (``Engine.stop``); its session stays and resumes with its next input."""
    thread_id = a.text(t.args, "thread_id")
    reason = a.text(t.args, "reason", limit=WORD_MAX)
    message_ids = a.ids(t.args, "context_message_ids", limit=MAX_CITED)

    def check(conn) -> tuple[dict[str, Any], dict[str, Any] | None]:
        thread = _thread(conn, t, thread_id)
        turn = _running_turn(conn, thread["session_id"])
        _owner_turn_guard(turn, _cited(conn, t, message_ids), "stop")
        return thread, turn
    thread, turn = await t.engine.store.read(check)
    result = await t.engine.stop(thread["session_id"], by=STOPPED_BY)
    log.info("storm comms: %s stopped thread %s (%s)", t.caller.session_id, thread_id,
             "a turn" if result.stopped else "nothing running")

    def record(w: Writes) -> dict[str, Any]:
        task = tasks.of_thread(w, t.caller.chat_id, thread_id)
        if task is not None:
            tasks.move(w, task, state="stopped", actor=t.caller.session_id)
        requests.for_thread(w, chat_id=t.caller.chat_id, thread=thread, what="stopped",
                            cause=result.turn_id or w.now, note=reason, state="stopped", states=("open",))
        _control(w, t, thread, action="stop", reason=reason, turn_id=result.turn_id or (turn or {}).get("id"),
                 say=f"The project coordinator stopped this thread: {reason}" if result.stopped else None)
        return {"thread_id": thread_id, "stopped": result.stopped}
    return await t.write(record)


async def change_thread_setup(t: ToolCall) -> dict[str, Any]:
    """Change one of the coordinator's threads' model or effort on its own session (``Engine.update``)."""
    thread_id = a.text(t.args, "thread_id")
    model = a.text(t.args, "model", required=False, limit=WORD_MAX)
    effort = a.effort(t.args)
    if model is None and effort is None:
        raise CommsError("missing_argument", "Pass model, effort or both.")
    thread = await t.engine.store.read(lambda conn: _thread(conn, t, thread_id))
    session = await t.engine.update(thread["session_id"], model=model, effort=effort)
    said = " and ".join(f"{key} to {value}" for key, value in (("the model", model), ("effort", effort)) if value)

    reset = session.get("effort_reset")

    def record(w: Writes) -> dict[str, Any]:
        _control(w, t, thread, action="setup", reason=None, turn_id=None,
                 say=f"The project coordinator set {said}.")
        if reset and reset["applied"]:                  # the effort the new model doesn't take, said on the thread
            rows.add_message(w, chat_id=t.caller.chat_id, thread_ts=thread["ts"], author_kind="system",
                             author_id="xo", text=reset["why"])
        return {"thread_id": thread_id, "model": session["model"], "effort": session["effort"],
                "applies": "next_turn" if session["busy"] else "now"}
    return await t.write(record)


async def continue_thread(t: ToolCall) -> dict[str, Any]:
    """Move a thread's work to a new linked thread (``chats.continuation``).
    On its own a coordinator may do it only while the thread's runtime can't
    take work; otherwise it cites the owner's message asking for it."""
    from app.services.chats.threads import continuation

    caller = t.caller
    thread_id = a.text(t.args, "thread_id")
    reason = a.text(t.args, "reason", limit=WORD_MAX)
    agent = a.text(t.args, "agent", required=False, limit=WORD_MAX)
    model = a.text(t.args, "model", required=False, limit=WORD_MAX)
    effort = a.effort(t.args)
    instructions = a.text(t.args, "instructions", required=False)
    message_ids = a.ids(t.args, "context_message_ids", limit=MAX_CITED)
    chat = await t.chats.chat(caller.chat_id)

    def check(conn) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return _thread(conn, t, thread_id), _cited(conn, t, message_ids)
    thread, cited = await t.engine.store.read(check)
    if not any(m["author_kind"] == "owner" for m in cited):
        health = await t.engine.health((await t.engine.meta(thread["session_id"])).agent)
        if health.usable:
            raise CommsError("owner_must_ask", "The thread's runtime can take work now, so move it only when the "
                                               "owner asks: cite their message in context_message_ids, or "
                                               "ask the owner first (ask, to \"founder\").")
    result = await continuation.continue_thread(t.chats, chat, thread["ts"], agent=agent, model=model, effort=effort,
                                                reason=reason, instructions=instructions, by=caller.role)
    return await t.write(lambda w: result)


def _count(args: Mapping[str, Any], key: str) -> int | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise CommsError("invalid_argument", f"{key} is a whole number from 1.")
    return value


async def set_thread_resolved(t: ToolCall) -> dict[str, Any]:
    resolved = a.flag(t.args, "resolved")
    thread_id = a.text(t.args, "thread_id", required=False)

    def fn(w: Writes) -> dict[str, Any]:
        thread = _thread(w, t, thread_id)
        was = thread["state"] == "resolved"
        if was != resolved:
            rows.update_thread(w, thread["chat_id"], thread["ts"], resolved_at=w.now if resolved else None)
            if resolved:
                t.chats.thread_resolved(w, thread["chat_id"], thread["ts"])
        return {"thread_id": thread["ts"], "resolved": resolved, "transitioned": was != resolved}
    return await t.write(fn)


async def rename_thread(t: ToolCall) -> dict[str, Any]:
    title = a.text(t.args, "title", limit=TITLE_MAX)
    thread_id = a.text(t.args, "thread_id", required=False)

    def fn(w: Writes) -> dict[str, Any]:
        thread = _thread(w, t, thread_id)
        rows.update_thread(w, thread["chat_id"], thread["ts"], title=title)
        return {"thread_id": thread["ts"], "title": title}
    return await t.write(fn)


async def set_thread_label(t: ToolCall) -> dict[str, Any]:
    if "label" not in t.args:
        raise CommsError("missing_argument", "label is required (null clears it).")
    label = a.text(t.args, "label", required=False, limit=LABEL_MAX)
    thread_id = a.text(t.args, "thread_id", required=False)

    def fn(w: Writes) -> dict[str, Any]:
        thread = _thread(w, t, thread_id)
        rows.update_thread(w, thread["chat_id"], thread["ts"], label=label)
        return {"thread_id": thread["ts"], "label": label}
    return await t.write(fn)
