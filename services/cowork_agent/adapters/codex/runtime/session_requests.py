"""Answers what Codex asks during a turn: the permission and question half of a session."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
from typing import Any, Awaitable, Callable, Mapping

from services.cowork_agent.adapters.codex.runtime import params as p
from services.cowork_agent.adapters.codex.runtime.rpc import METHOD_NOT_FOUND, Line
from services.cowork_agent.adapters.codex.runtime.session_values import (
    DEFAULT_DENY, DENY_NOTE, HOST_ERROR, REFUSED_REQUESTS, REQUEST_TIMEOUT_S, WITHDRAWN, _WITHDRAWN,
)
from services.cowork_agent.adapters.codex.runtime.tools import (
    Call, describe_change, describe_command, file_call_id, one_line, own_edit, skill_read,
)
from services.cowork_agent.adapters.codex.runtime.wire import Out
from services.cowork_agent.adapters.contract import (
    REVIEWED_BY_HOST, PermissionDecision, PermissionRequest, PermissionRequested, PermissionResolved,
    Question, QuestionAnswered, QuestionAsked, RuntimeFailure, SupportItem,
)
from services.cowork_agent.adapters.questions import native_answer, options as question_options

log = logging.getLogger("services.cowork_agent.adapters.codex.runtime.session")


class RequestAnswers:
    """What ``CodexSession`` answers to the requests Codex sends."""

    # ── requests codex sends ─────────────────────────────────────────────

    def _on_request(self, line: Line) -> None:
        request_id = line.msg.get("id")
        if request_id in self._handlers:
            return
        method = line.method
        handlers: dict[str, Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]]] = {
            "item/commandExecution/requestApproval": self._command_approval,
            "item/fileChange/requestApproval": self._change_approval,
            "item/permissions/requestApproval": self._permissions_approval,
            "item/tool/requestUserInput": self._user_input,
            "mcpServer/elicitation/request": self._elicitation,
            "item/tool/call": self._tool_call,
            "applyPatchApproval": self._legacy_approval,
            "execCommandApproval": self._legacy_approval,
        }
        handler = handlers.get(method)
        item_id = line.params.get("itemId")
        if method == "mcpServer/elicitation/request" and not isinstance(item_id, str):
            item_id = self._wire.open_mcp_call(line.params.get("threadId"),
                                              str(line.params.get("serverName") or ""), None)
        self._wire.hold_item(item_id)
        if handler is None:
            task = asyncio.create_task(self._refuse(request_id, method), name=f"codex-request:{request_id}")
        else:
            task = asyncio.create_task(self._answer(request_id, method, handler, line.params),
                                       name=f"codex-request:{request_id}")
        self._handlers[request_id] = task

        def finished(_task: asyncio.Task) -> None:
            self._handlers.pop(request_id, None)
            self._wire.release_item(item_id)
        task.add_done_callback(finished)

    async def _refuse(self, request_id: Any, method: str) -> None:
        if method not in REFUSED_REQUESTS:
            await self._deliver(self._wire.unknown(f"request {method}"))
        with contextlib.suppress(RuntimeFailure):
            await self._rpc.respond_error(request_id, METHOD_NOT_FOUND, f"XO doesn't serve {method}")

    async def _answer(self, request_id: Any, method: str,
                      handler: Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]],
                      params: dict[str, Any]) -> None:
        """Answer one request of codex's. An approval whose handling fails
        for any reason is declined, never left unanswered (fail closed)."""
        try:
            result = await handler(request_id, params)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a bug here must still answer, and an approval is declined
            log.exception("codex session %s: answering %s %s failed", self.id, method, request_id)
            result = _refusal(method)
        self._answered.add(request_id)
        with contextlib.suppress(RuntimeFailure):
            await self._rpc.respond(request_id, result)
        after = self._after.pop(request_id, None)
        if after is not None:
            await after()

    def _on_resolved(self, request_id: object) -> None:
        """codex settled a request itself (its turn ended, it was
        interrupted): stop waiting for the host on it."""
        if request_id in self._answered:
            self._answered.discard(request_id)       # our own answer, confirmed
            return
        task = self._handlers.get(request_id)
        if task is not None and not task.done():
            self._withdrawn.add(request_id)
            task.cancel()

    async def _command_approval(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        run = self._wire.run_of(params.get("threadId"))
        call = describe_command(params)
        cwd = params.get("cwd") if isinstance(params.get("cwd"), str) else self._spec.cwd
        if self._mode in REVIEWED_BY_HOST and await asyncio.to_thread(
                skill_read, params.get("commandActions"), cwd, self._codex_home):
            return {"decision": "accept"}       # codex reading its own skills, as claude's Skill tool
        item_id = params.get("itemId") if isinstance(params.get("itemId"), str) else None
        req = self._request(request_id, run, item_id, call, {"command": call.command or "", "cwd": cwd},
                            reason=params.get("reason"))
        decision = await self._refused(req) or await self._decide(request_id, req)
        return self._verdict(request_id, decision, req, params)

    async def _change_approval(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        run = self._wire.run_of(params.get("threadId"))
        item_id = params.get("itemId") if isinstance(params.get("itemId"), str) else None
        item = self._wire.item(item_id) or {}
        call = describe_change(item) if item else Call("edit_file", "apply_patch", "Change files", None,
                                                       "change files (codex didn't say which)")
        if self._accepts_edits() and call.paths and await asyncio.to_thread(own_edit, call.paths, self._spec.cwd):
            return {"decision": "accept"}
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        # one ask for the whole patch, shown on its first file's row
        req = self._request(request_id, run, file_call_id(item_id, 0) if item_id else None, call,
                            {"changes": changes}, reason=params.get("reason"))
        decision = await self._refused(req) or await self._decide(request_id, req)
        return self._verdict(request_id, decision, req, params)

    async def _refused(self, req: PermissionRequest) -> PermissionDecision | None:
        """A deny the spec itself makes (``tools.deny``), before any host:
        reported like any answer. Never for a coordinator, whose asks all go
        to the host's read-only policy (it denies these too)."""
        if self._coordinator or req.kind not in self._denied_kinds:
            return None
        decision = PermissionDecision(allow=False, message=f"this session may not {req.kind.replace('_', ' ')}")
        await self._deliver([Out(PermissionRequested, {"request": req, "run": req.run}),
                             Out(PermissionResolved, {"request_id": req.request_id, "decision": decision,
                                                      "run": req.run})])
        return decision

    def _accepts_edits(self) -> bool:
        """In ``accept_edits``, a thread can make its own edits without asking."""
        return not self._coordinator and self._mode == "accept_edits"

    async def _permissions_approval(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        """Pass Codex's request for wider sandbox permissions to the host."""
        run = self._wire.run_of(params.get("threadId"))
        wanted = params.get("permissions") if isinstance(params.get("permissions"), dict) else {}
        reason = params.get("reason") if isinstance(params.get("reason"), str) else None
        call = Call("other", "permissions", "Grant codex more permissions", None,
                    one_line(f"grant codex more permissions: {reason or json.dumps(wanted)}"))
        req = self._request(request_id, run, params.get("itemId"), call, {"permissions": wanted}, reason=reason)
        if self._coordinator:
            decision = PermissionDecision(allow=False, message="a coordinator is read-only")
            await self._deliver([Out(PermissionRequested, {"request": req, "run": run}),
                                 Out(PermissionResolved, {"request_id": req.request_id, "decision": decision,
                                                          "run": run})])
        else:
            decision = await self._decide(request_id, req)
        granted = {k: v for k, v in wanted.items() if k in ("fileSystem", "network")} if decision.allow else {}
        return {"permissions": granted, "scope": "turn"}

    async def _legacy_approval(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        """codex's v1 approval shapes: never expected from a v2 thread, so
        refused (and reported) rather than guessed at."""
        await self._deliver(self._wire.unknown("a v1 approval request"))
        return {"decision": "denied"}

    async def _tool_call(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        call_id = params.get("callId") if isinstance(params.get("callId"), str) else str(request_id)
        name = str(params.get("tool") or "")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            result = await self._host.call_tool(call_id, name, args)
        except Exception:  # noqa: BLE001 - a failing host tool is the agent's error, never a crash
            log.exception("codex session %s: host tool %s failed", self.id, name)
            return {"contentItems": [{"type": "inputText", "text": HOST_ERROR}], "success": False}
        return {"contentItems": [{"type": "inputText", "text": result.content}], "success": not result.is_error}

    async def _elicitation(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        """An MCP server asks for input. XO's own servers never do; for the
        others the host decides whether codex may go ahead."""
        server = str(params.get("serverName") or "")
        spec_server = next((s for s in self._spec.mcp_servers if s.name == server), None)
        if spec_server is not None and spec_server.auto_approve:
            return {"action": "accept", "content": {}}
        if params.get("mode") not in ("form", "openai/form", "openaiForm"):
            return {"action": "decline"}
        run = self._wire.run_of(params.get("threadId"))
        message = str(params.get("message") or f"{server} asks to go ahead")
        tool = _elicited_tool(params)
        call_id = self._wire.open_mcp_call(params.get("threadId"), server, tool)
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        arguments = meta.get("tool_params") if isinstance(meta.get("tool_params"), dict) else {}
        digest = hashlib.sha256(json.dumps(arguments, sort_keys=True, default=str).encode()).hexdigest()
        call = Call("mcp", f"{server}/{tool or 'elicitation'}", one_line(message),
                    f"{server}/{tool}" if tool else server,
                    one_line(f"call `{tool}` on `{server}`" if tool else message), mcp=(server, tool or ""),
                    content_sha256=digest)
        req = self._request(request_id, run, call_id, call, {"server": server, "tool": tool, "arguments": arguments})
        decision = await self._decide(request_id, req)
        return {"action": "accept", "content": {}} if decision.allow else {"action": "decline"}

    # Codex asks this only in plan mode: in default mode its question tool is the feature
    # ``default_mode_request_user_input``, "under development" and off in the CLI tested 11-27, and XO
    # leaves it off until Codex ships it (a known vendor limit, docs/known-issues.md, local).
    async def _user_input(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        run = self._wire.run_of(params.get("threadId"))
        raw = params.get("questions") if isinstance(params.get("questions"), list) else []
        asked = [(str(q.get("id") or n), q, *question_options(q.get("options")))
                 for n, q in enumerate(raw) if isinstance(q, dict)]
        questions = tuple({"id": qid, "header": q.get("header"), "question": q.get("question"), "options": opts,
                           "multi": False, "secret": bool(q.get("isSecret"))} for qid, q, opts, _ in asked)
        offered = {qid: originals for qid, _q, _opts, originals in asked}
        rid = str(request_id)
        question = Question(request_id=rid, run=run, questions=questions, run_title=self._wire.run_title(run))
        await self._deliver([Out(QuestionAsked, {"question": question, "run": run})])
        failed = object()
        answer = await self._ask_host(
            request_id, lambda: self._host.answer_question(question),
            resolved=lambda a: Out(QuestionAnswered, {"request_id": rid, "run": run,
                                                      "answer": dict(a) if isinstance(a, Mapping) else {}}),
            valid=lambda a: isinstance(a, Mapping), fallback=failed)
        if not isinstance(answer, Mapping):
            return {"answers": {}}
        native = {str(key): native_answer(value, offered.get(str(key), {})) for key, value in answer.items()}
        return {"answers": {key: {"answers": [str(v) for v in value] if isinstance(value, (list, tuple))
                                  else [str(value)]} for key, value in native.items()}}

    def _request(self, request_id: Any, run: str | None, call_id: object, call: Call, inp: dict[str, Any], *,
                 reason: object = None) -> PermissionRequest:
        return PermissionRequest(
            request_id=str(request_id), run=run, call_id=call_id if isinstance(call_id, str) else None,
            tool=call.tool, kind=call.kind, summary=call.summary, input=inp, cwd=self._spec.cwd, paths=call.paths,
            command=call.command, url=call.url, mcp=call.mcp, content_sha256=call.content_sha256,
            run_title=self._wire.run_title(run), reason=reason if isinstance(reason, str) else None,
            scopes=("once", "session"))

    async def _decide(self, request_id: Any, req: PermissionRequest) -> PermissionDecision:
        """The host's answer, as long as it takes. Scope ``session`` is kept
        here, never written to codex's settings (ch 03 §2)."""
        await self._deliver([Out(PermissionRequested, {"request": req, "run": req.run})])

        def resolved(answer: object) -> Out:
            decision = answer if isinstance(answer, PermissionDecision) \
                else PermissionDecision(allow=False, message=WITHDRAWN)
            return Out(PermissionResolved, {"request_id": req.request_id, "decision": decision, "run": req.run})

        key = json.dumps([req.kind, req.command, list(req.paths), req.mcp, req.content_sha256], default=str)
        if key in self._session_allowed:
            decision = PermissionDecision(allow=True, scope="session")
            await self._deliver([resolved(decision)])
            return decision
        decision = await self._ask_host(request_id, lambda: self._host.decide_permission(req),
                                        resolved=resolved, valid=lambda a: isinstance(a, PermissionDecision),
                                        fallback=PermissionDecision(allow=False, message=HOST_ERROR))
        if decision.allow and decision.scope == "session":
            self._session_allowed.add(key)
        return decision

    def _verdict(self, request_id: Any, decision: PermissionDecision, req: PermissionRequest,
                 params: dict[str, Any]) -> dict[str, Any]:
        """codex's answer. A deny with a reason also steers the reason into
        the asking thread's turn once the decline is sent, since ``decline``
        can't carry it (R3)."""
        if decision.allow:
            return {"decision": "accept"}
        if req.call_id:
            self._wire.denied.add(req.call_id)
        if decision.stop_turn:
            return {"decision": "cancel"}
        message = decision.message or DEFAULT_DENY
        thread = params.get("threadId") if isinstance(params.get("threadId"), str) else self.native_id
        turn = params.get("turnId") if isinstance(params.get("turnId"), str) else None
        note = DENY_NOTE.format(what=req.summary, why=message)
        self._after[request_id] = lambda: self._note(thread, turn, note)
        return {"decision": "decline"}

    async def _note(self, thread: str, turn: str | None, text: str) -> None:
        """Steer a system note into a running turn; for the root with no turn
        running, it goes with the next input instead."""
        if turn:
            try:
                await self._rpc.request("turn/steer", {"threadId": thread, "expectedTurnId": turn,
                                                       "input": p.note_input(text)}, timeout=REQUEST_TIMEOUT_S)
                return
            except RuntimeFailure as exc:
                log.info("codex session %s: a note couldn't join turn %s (%s)", self.id, turn, exc.message)
        if thread == self.native_id:
            self._notes.append(text)

    async def _ask_host(self, request_id: Any, call: Callable[[], Awaitable[Any]], *,
                        resolved: Callable[[object], Out], valid: Callable[[Any], bool], fallback: Any) -> Any:
        """Wait for the host, as long as it takes. A host that raises or
        answers something malformed gets ``fallback``, a deny: fail closed.
        A request codex settles itself is recorded as resolved, then the wait
        is cancelled."""
        if self.state in ("idle", "running"):
            self.state = "waiting_host"
        try:
            answer = await call()
        except asyncio.CancelledError:
            if request_id in self._withdrawn:
                self._withdrawn.discard(request_id)
                await asyncio.shield(self._deliver([resolved(_WITHDRAWN)]))
            raise
        except Exception:  # noqa: BLE001 - any host failure is a deny, never an allow
            log.exception("codex session %s: the host failed to answer %s", self.id, request_id)
            answer = fallback
        else:
            if not valid(answer):
                log.error("codex session %s: the host answered %s with a %s", self.id, request_id,
                          type(answer).__name__)
                answer = fallback
        finally:
            if self.state == "waiting_host" and len(self._handlers) <= 1:
                self.state = "running" if self._wire.current_turn else "idle"
        await self._deliver([resolved(answer)])
        return answer


def _native(feature: str, mechanism: str) -> SupportItem:
    return SupportItem(feature=feature, support="native", mechanism=mechanism, enforced_by="cli")


_TOOL_ASKED = re.compile(r'run tool "([^"]+)"\?\s*$')


def _elicited_tool(params: dict[str, Any]) -> str | None:
    """The MCP tool an elicitation asks about. codex 0.162.1 asks about a
    tool call of a server that isn't auto-approved as a form elicitation
    (``_meta.codex_approval_kind: mcp_tool_call``) whose message names the
    tool: 'Allow the x MCP server to run tool "post_message"?'."""
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    for key in ("tool", "tool_name", "toolName"):
        if isinstance(meta.get(key), str) and meta[key]:
            return meta[key]
    found = _TOOL_ASKED.search(str(params.get("message") or ""))
    return found.group(1) if found else None


def _refusal(method: str) -> dict[str, Any]:
    """What a request gets when answering it failed: never a yes."""
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        return {"decision": "decline"}
    if method == "item/permissions/requestApproval":
        return {"permissions": {}, "scope": "turn"}
    if method == "mcpServer/elicitation/request":
        return {"action": "decline"}
    if method == "item/tool/requestUserInput":
        return {"answers": {}}
    if method == "item/tool/call":
        return {"contentItems": [{"type": "inputText", "text": HOST_ERROR}], "success": False}
    if method in ("applyPatchApproval", "execCommandApproval"):
        return {"decision": "denied"}
    return {}
