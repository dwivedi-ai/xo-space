"""What the engine gives a runtime: the answer to its questions, XO's tools, and the start of its process."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
from typing import TYPE_CHECKING, Any, Mapping

from app.db.repositories import sessions as sessions_db
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.control import marker
from services.cowork_agent.storm.engine.model import Ask, CallRef, Decision
from services.cowork_agent.storm.engine.ports import Writes
from services.cowork_agent.storm.engine.raw_turns import TeedProcess
from services.cowork_agent.storm.engine.session_calls import HOST_ERROR
from services.cowork_agent.storm.engine.session_state import CLOSE_GRACE_S
from services.cowork_agent.storm.review import Action, Verdict, action_sha256, decide, request_sha256
from services.timestamps import now_iso

if TYPE_CHECKING:
    from services.cowork_agent.storm.engine.session import LiveSession

log = logging.getLogger(__name__)


class EngineHost:
    """The ``Host`` one attached process calls back into (ch 01 §4.5)."""

    def __init__(self, live: LiveSession) -> None:
        self.live = live
        self.launcher = _Launcher(live)

    async def decide_permission(self, req: c.PermissionRequest) -> c.PermissionDecision:
        live = self.live
        verdict = None
        if live.opened_mode in c.REVIEWED_BY_HOST:
            try:
                ctx, ref = await live.policy_context()
                verdict = decide(Action.from_request(req, ref), ctx)
                if verdict.effect == "allow":
                    if not await self._spend(verdict):
                        return c.PermissionDecision(allow=False, message="That one-time permission was already used; "
                                                                         "ask again.")
                    return c.PermissionDecision(allow=True)
                if verdict.effect == "deny":
                    return c.PermissionDecision(allow=False, message=verdict.message)
            except Exception:  # noqa: BLE001 - fail closed: any failure here is a deny
                log.exception("storm: deciding a %s check for session %s failed", req.kind, live.meta.id)
                return c.PermissionDecision(allow=False, message=HOST_ERROR)
        call = CallRef(session_id=live.meta.id, epoch=live.epoch, kind="permission", tool=req.tool,
                       input_sha256=request_sha256(req), summary=_what(req))
        answer = await self._hold("permission", req.request_id, call, Ask(
            kind="permission", title=req.summary, request=req, verdict=verdict, call=call, run=req.run,
            run_title=req.run_title, **self._where()))
        if isinstance(answer, c.PermissionDecision):
            return answer
        return c.PermissionDecision(allow=answer.allow, message=answer.message, scope=answer.scope,
                                    updated_input=answer.updated_input)

    async def answer_question(self, q: c.Question) -> Mapping[str, Any]:
        live = self.live
        title = "; ".join(str(x.get("question") or "") for x in q.questions) or "A question for you"
        asked = hashlib.sha256(json.dumps(list(q.questions), sort_keys=True, default=str).encode()).hexdigest()
        call = CallRef(session_id=live.meta.id, epoch=live.epoch, kind="question", tool="question",
                       input_sha256=action_sha256(kind="ask", tool="question", content_sha256=asked), summary=title)
        answer = await self._hold("question", q.request_id, call, Ask(
            kind="question", title=title, question=q, call=call, run=q.run, run_title=q.run_title,
            **self._where()))
        if not isinstance(answer, Decision):    # no item could open: the runtime denies (host error)
            raise RuntimeError(answer.message)
        return dict(answer.answers or {})

    async def call_tool(self, call_id: str, name: str, args: Mapping[str, Any]) -> c.ToolResult:
        return c.ToolResult(content=f"XO serves no host tool named {name}", is_error=True)

    async def _hold(self, kind: str, request_id: str, call: CallRef, ask: Ask) -> Any:
        """Hold for the person; a deny (``PermissionDecision``) when no review
        item could be opened (fail closed)."""
        try:
            return await self.live.hold(kind, request_id, ask, call)
        except Exception as exc:  # noqa: BLE001 - no item, no answer: a deny
            message = getattr(exc, "message", None) or HOST_ERROR
            log.warning("storm: could not ask the person for session %s: %s", self.live.meta.id, message)
            return c.PermissionDecision(allow=False, message=message)

    def _where(self) -> dict[str, Any]:
        live = self.live
        return {"session_id": live.meta.id, "epoch": live.epoch, "chat_id": live.meta.chat_id,
                "thread_ts": live.meta.thread_ts, "turn_id": live.facts.turn.id if live.facts.turn else None}

    async def _spend(self, verdict: Verdict) -> bool:
        """Spend the grant and count the rules that allowed, in one
        transaction. False if the grant was spent meanwhile."""
        if verdict.grant_id is None and not verdict.rules_used:
            return True
        grant, used = verdict.grant_id, verdict.rules_used

        def spend(w: Writes) -> bool:
            if grant and sessions_db.spend_grant(w, grant, w.now) != 1:
                return False
            sessions_db.count_rule_uses(w.tx.conn, used)
            return True
        return await self.live.write(spend)


class _Launcher:
    """``contract.Launcher`` on the one executor: every process is registered
    in ``procs`` (pid, start time, session, epoch) until it is reaped, so boot
    recovery can stop one a crash left behind (ch 07 §9.3). Each carries the
    XO process marker (``control.marker``), which its children inherit, so a
    halt finds the session's work wherever it went."""

    def __init__(self, live: LiveSession) -> None:
        self.live = live

    async def spawn(self, argv, *, cwd: str, env: Mapping[str, str], label: str):
        live = self.live
        env = marker.marked(env, marker.Mark(live.engine.space, live.meta.id, live.epoch))
        handle = await live.engine.spawn(argv, cwd=cwd, env=env, label=label)
        row = (handle.pid, handle.start_ticks or 0, live.meta.id, live.epoch, str(argv[0]), now_iso())
        try:
            await live.engine.write(lambda w: sessions_db.register_proc(w, row))
        except BaseException:
            await handle.terminate(CLOSE_GRACE_S)     # unregistered, it must not run
            # A write cancelled by shutdown may still have committed; with no
            # reaper its row would outlive the process it names.
            with contextlib.suppress(Exception):
                await live.engine.write(lambda w: sessions_db.delete_proc(w, row[:2]))
            raise
        live.pid = handle.pid
        live.engine.advisory.track_process(live.meta.id, handle.pid, handle.start_ticks, agent=live.meta.agent,
                                           account=live.account)
        live.engine.reap_later(handle, row[:2])
        return TeedProcess(handle, live.raw_turns)


def _what(req: c.PermissionRequest) -> str:
    """What the person is asked about, in one phrase: the exact command where
    there is one (ch 15 §6.2: "approval of `npm install p-retry@6`")."""
    return f"`{req.command}`" if req.command else req.summary
