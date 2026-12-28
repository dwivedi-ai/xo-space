"""Answers what agy's plugin asks during a turn: the permission and question half of a session."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from functools import partial
from typing import Any, Callable, Mapping

from app.agents.antigravity.runtime.env import agy_home
from app.agents.antigravity.runtime.install import agy_server_name, spec_server_name
from app.agents.antigravity.runtime.mcp_relay import always_load, unmounted
from app.agents.antigravity.runtime.session_values import (
    AGY_DECIDES,
    ANSWERED,
    COORDINATOR_ADDENDUM,
    DEFAULT_DENY,
    DEFINE_REFUSED,
    HOST_ERROR,
    NOT_ANSWERED,
    PERMISSION_TOOL,
    PLAN_ONLY,
    PROTECTED,
    SERVERS_NOTE,
    SUBAGENT_COMMS,
    SUBAGENT_NOTE,
    TERMINAL_NOTE,
    UNPLACED,
    _WITHDRAWN,
    WRITES,
)
from app.agents.antigravity.runtime.tools import (
    INTERNAL,
    PERMISSION_ASKS,
    QUESTIONS,
    Call,
    artifact_write,
    describe,
    inside,
    own_edit,
    protected_any,
)
from app.agents.antigravity.runtime.wire import Out
from app.agents.shared.contract import (
    REVIEWED_BY_HOST,
    PermissionDecision,
    PermissionRequest,
    PermissionRequested,
    PermissionResolved,
    Question,
    QuestionAnswered,
    QuestionAsked,
)
from app.agents.shared.questions import options as question_options
from app.agents.shared.wording import one_line

log = logging.getLogger("app.agents.antigravity.runtime.session")


class HookAnswers:
    """What ``AgySession`` answers to the plugin's calls (``hooks.Handler``)."""

    # ── the plugin's calls (hooks.Handler) ───────────────────────────────

    def _root(self, payload: Mapping[str, Any]) -> bool:
        conv = payload.get("conversationId")
        return not conv or conv == self.native_id

    async def on_hook(self, event: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        try:
            if event == "PreToolUse":
                return await self._pre_tool(payload)
            if event == "SessionStart":
                return self._session_start(payload)
            if event == "PreInvocation":
                return self._pre_invocation(payload)
            if event == "Stop" and self._root(payload):
                # protojson leaves out a false value: only an explicit true is idle
                self._loop_idle = payload.get("fullyIdle") is True
                self._stop_seen = True
                self._stops_heard += 1
                if self._loop_idle and self._wire.live_runs():
                    # nothing agy started still runs: its sub-agents are done
                    outs = [o for run in self._wire.live_runs() for o in self._wire.finish_run(run, "completed", None)]
                    await self._deliver(outs)
                if self._loop_idle and self._wire.current is None:
                    asyncio.ensure_future(self._idle_if_done())
            return {}
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a bug here refuses the call, never allows it
            log.exception("agy session %s: answering agy's %s failed", self.id, event)
            if event == "PreToolUse":
                return {"decision": "deny", "reason": HOST_ERROR}
            return {}

    def _session_start(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not self._root(payload):
            return {}
        text = self.role_text()
        if not text:
            return {}
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}

    def role_text(self) -> str:
        """The role's prompt, and what agy needs told about XO's tools."""
        spec = self._spec
        parts = [spec.system_prompt.text] if spec.system_prompt and spec.system_prompt.text else []
        if self._coordinator:
            parts.append(COORDINATOR_ADDENDUM)
        if spec.mcp_servers:
            parts.append(SERVERS_NOTE.format(names=", ".join(f"`{s.name}` is `{agy_server_name(s.name)}`"
                                                             for s in spec.mcp_servers)))
        terminal = [f"`{t}` on `{agy_server_name(s.name)}`" for s in spec.mcp_servers for t in s.terminal_tools]
        if terminal:
            parts.append(TERMINAL_NOTE.format(tools=", ".join(terminal)))
            parts.append(SUBAGENT_NOTE.format(servers=" or ".join(
                f"`{agy_server_name(s.name)}`" for s in spec.mcp_servers if s.terminal_tools)))
        return "\n\n".join(parts)

    def _pre_invocation(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not self._root(payload) or payload.get("invocationNum") != 0:
            return {}
        text = payload.get("lastUserInput") if isinstance(payload.get("lastUserInput"), str) else None
        waiting = self._contexts.get(text) if text is not None else None
        context = waiting.popleft() if waiting else None
        if waiting is not None and not waiting:
            self._contexts.pop(text, None)
        if not context:
            return {}
        return {"injectSteps": [{"ephemeralMessage": context}]}

    async def _pre_tool(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        call_obj = payload.get("toolCall") if isinstance(payload.get("toolCall"), Mapping) else {}
        tool = str(call_obj.get("name") or "")
        args = call_obj.get("args") if isinstance(call_obj.get("args"), Mapping) else {}
        conv = payload.get("conversationId") if isinstance(payload.get("conversationId"), str) else self.native_id
        call_id = self._hook_call_id(payload, call_obj, conv)
        run = None if self._root(payload) else conv
        artifacts = payload.get("artifactDirectoryPath") if isinstance(payload.get("artifactDirectoryPath"),
                                                                       str) else None
        call = await asyncio.to_thread(partial(describe, servers=self._wire.servers), tool, args, self._spec.cwd)
        approve = {"decision": "auto_approve"}

        if tool in INTERNAL:
            return approve
        if not self._coordinator and (call.kind in self._denied_kinds or tool in self._denied_tools
                                      or self._denied_ref(call)):
            return await self._refused(call_id, run, call, args,
                                       f"this session may not {call.kind.replace('_', ' ')}")
        if tool in QUESTIONS:
            return await self._question(call_id, run, args)
        if call.kind == "mcp":
            return await self._mcp_call(call_id, run, call, args)
        # agy's own Auto or Skip decides everything below; XO's rules are for the modes XO reviews
        native = self._native_answer()
        if native is not None:
            return native
        if tool in PERMISSION_ASKS:
            return self._deny(call_id, PERMISSION_TOOL)
        if tool in ("define_subagent", "browser_subagent") or \
                tool == "invoke_subagent" and args.get("TypeName") not in (None, "", "self"):
            # a custom type's calls didn't reach XO's hook (seen live on agy 1.4.10): XO couldn't check them
            return self._deny(call_id, DEFINE_REFUSED)
        if call.kind in ("read", "list", "search") and call.paths and \
                await asyncio.to_thread(self._own_files, call.paths, artifacts):
            return approve
        if call.kind in WRITES:
            if await asyncio.to_thread(artifact_write, call.paths, artifacts):
                if run is None and isinstance(args.get("ArtifactMetadata"), Mapping) and \
                        args["ArtifactMetadata"].get("RequestFeedback") and isinstance(args.get("Content"), str):
                    self._plan_text = args["Content"]
                return approve
            if not call.paths:
                return await self._refused(call_id, run, call, args, UNPLACED)
            pattern = await asyncio.to_thread(protected_any, call.paths, self._spec.cwd)
            if pattern is None and await asyncio.to_thread(self._agy_setup, call.paths):
                pattern = "~/.gemini/**"
            if pattern is not None:
                return await self._refused(call_id, run, call, args, PROTECTED.format(pattern=pattern))
        if self._coordinator:
            return await self._ask(call_id, run, call, args)
        if self._mode == "plan" and call.kind in WRITES:
            return self._deny(call_id, PLAN_ONLY)
        if self._mode == "accept_edits" and call.kind in WRITES and \
                await asyncio.to_thread(own_edit, call.paths, self._spec.cwd):
            return approve
        return await self._ask(call_id, run, call, args)

    def _hook_call_id(self, payload: Mapping[str, Any], call_obj: Mapping[str, Any], conv: str) -> str:
        """The id of the call XO's hook is asked about, as the wire names it:
        ``<conversation>:<step index>`` on stream-json."""
        return f"{conv}:{payload.get('stepIdx')}"

    def _native_answer(self) -> dict[str, Any] | None:
        """Let the CLI decide in native Auto or approve in native Skip."""
        if self._coordinator or self._mode in REVIEWED_BY_HOST:
            return None
        if self._mode == "auto":
            return dict(AGY_DECIDES)
        if self._mode == "bypass":
            return {"decision": "auto_approve"}
        return None

    def _denied_ref(self, call: Call) -> bool:
        """The spec's ``shell:<prefix>`` and ``mcp:<server>/<tool|*>`` denies."""
        for ref in self._spec.tools.deny:
            if ref.startswith("shell:") and call.command and call.command.strip().startswith(ref[6:].strip()):
                return True
            if ref.startswith("mcp:") and call.mcp:
                server, _, tool = ref[4:].partition("/")
                name = spec_server_name(call.mcp[0]) or call.mcp[0]
                if name == server and tool in ("*", call.mcp[1]):
                    return True
        return False

    def _own_files(self, paths: tuple[str, ...], artifacts: str | None) -> bool:
        """Reads of agy's own MCP tool schemas, its skills, or this
        conversation's artifacts: agy reads a tool's schema before it calls
        one, where claude has the schema already."""
        home = agy_home()
        roots = [str(home / "mcp"), str(home / "builtin"), str(home / "skills")] + ([artifacts] if artifacts else [])
        return all(any(inside(p, r) for r in roots) for p in paths)

    def _agy_setup(self, paths: tuple[str, ...]) -> bool:
        """A path in agy's own setup (``~/.gemini``: its settings, plugins, XO's
        hook among them), outside this conversation's artifact folder."""
        root = str(agy_home().parent)
        return any(inside(p, root) for p in paths)

    def _deny(self, call_id: str, reason: str) -> dict[str, Any]:
        self._wire.denied.add(call_id)
        return {"decision": "deny", "reason": reason}

    async def _mcp_call(self, call_id: str, run: str | None, call: Call, args: Mapping[str, Any]) -> dict[str, Any]:
        agy_name = call.mcp[0] if call.mcp else ""
        name = spec_server_name(agy_name)
        server = self._servers.get(name) if name else None
        if server is not None and run is not None and server.terminal_tools:
            return self._deny(call_id, SUBAGENT_COMMS.format(server=agy_name))
        if server is not None and server.auto_approve:
            return {"decision": "auto_approve"}
        native = self._native_answer()
        if native is not None:
            return native
        neutral = replace(call, mcp=(server.name if server else agy_name, call.mcp[1] if call.mcp else ""))
        return await self._ask(call_id, run, neutral, args)

    def _request(self, call_id: str, run: str | None, call: Call, args: Mapping[str, Any]) -> PermissionRequest:
        return PermissionRequest(
            request_id=f"agy-{call_id}", run=run, call_id=call_id, tool=call.tool, kind=call.kind,
            summary=call.summary, input=dict(args), cwd=self._spec.cwd, paths=call.paths, command=call.command,
            url=call.url, mcp=call.mcp, content_sha256=call.content_sha256, run_title=self._wire.run_title(run),
            description=call.description, scopes=("once", "session"))

    async def _refused(self, call_id: str, run: str | None, call: Call, args: Mapping[str, Any],
                       reason: str) -> dict[str, Any]:
        """A deny the runtime makes itself, reported like any answer."""
        req = self._request(call_id, run, call, args)
        decision = PermissionDecision(allow=False, message=reason)
        await self._deliver([Out(PermissionRequested, {"request": req, "run": run}),
                             Out(PermissionResolved, {"request_id": req.request_id, "decision": decision,
                                                      "run": run})])
        return self._deny(call_id, reason)

    async def _ask(self, call_id: str, run: str | None, call: Call, args: Mapping[str, Any]) -> dict[str, Any]:
        """The host's answer, as long as it takes. Scope ``session`` is kept
        here, never written into agy's settings."""
        req = self._request(call_id, run, call, args)
        key = json.dumps([req.kind, req.tool, req.command, list(req.paths), req.url, req.mcp, req.content_sha256],
                         default=str)
        await self._deliver([Out(PermissionRequested, {"request": req, "run": run})])

        def resolved(answer: object) -> Out:
            decision = answer if isinstance(answer, PermissionDecision) \
                else PermissionDecision(allow=False, message="agy withdrew the request")
            return Out(PermissionResolved, {"request_id": req.request_id, "decision": decision, "run": run})

        if key in self._session_allowed:
            decision = PermissionDecision(allow=True, scope="session")
            await self._deliver([resolved(decision)])
            return {"decision": "auto_approve"}
        decision = await self._ask_host(lambda: self._host.decide_permission(req), resolved=resolved,
                                        valid=lambda d: isinstance(d, PermissionDecision),
                                        fallback=PermissionDecision(allow=False, message=HOST_ERROR))
        if decision.allow:
            if decision.scope == "session":
                self._session_allowed.add(key)
            return {"decision": "auto_approve"}
        if decision.stop_turn:
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.interrupt()))
        return self._deny(call_id, decision.message or DEFAULT_DENY)

    async def _ask_host(self, call: Callable[[], Any], *, resolved: Callable[[object], Out],
                        valid: Callable[[Any], bool], fallback: Any) -> Any:
        """Wait for the host as long as it takes. A host that raises or
        answers something malformed gets ``fallback``, a deny. If agy drops
        the call (the hook's process went away), the wait is cancelled and
        the request reported withdrawn."""
        task = asyncio.ensure_future(call())
        self._held.add(task)
        if self.state in ("idle", "running"):
            self.state = "waiting_host"
        try:
            answer = await asyncio.shield(task)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.shield(self._deliver([resolved(_WITHDRAWN)]))
            raise
        except Exception:  # noqa: BLE001 - any host failure is a deny, never an allow
            log.exception("agy session %s: the host failed to answer", self.id)
            answer = fallback
        else:
            if not valid(answer):
                log.error("agy session %s: the host answered with a %s", self.id, type(answer).__name__)
                answer = fallback
        finally:
            self._held.discard(task)
            if self.state == "waiting_host" and not self._held:
                self.state = "running" if self._wire.current is not None or self._wire.pending else "idle"
        await self._deliver([resolved(answer)])
        return answer

    async def _question(self, call_id: str, run: str | None, args: Mapping[str, Any]) -> dict[str, Any]:
        raw = args.get("questions") if isinstance(args.get("questions"), list) else []
        # A "(Recommended)" suffix becomes the contract's flag, as on claude and codex; agy reads the answer
        # as text, so the chosen label needs no mapping back.
        questions = tuple({
            "id": str(n), "header": q.get("header"), "question": q.get("question"),
            "options": question_options([{"label": str(o)} if not isinstance(o, Mapping) else o
                                         for o in q.get("options") or []])[0],
            "multi": bool(q.get("is_multi_select")), "secret": False,
        } for n, q in enumerate(raw) if isinstance(q, Mapping))
        rid = f"agy-{call_id}"
        question = Question(request_id=rid, run=run, questions=questions, run_title=self._wire.run_title(run))
        await self._deliver([Out(QuestionAsked, {"question": question, "run": run})])
        failed = object()
        answer = await self._ask_host(
            lambda: self._host.answer_question(question),
            resolved=lambda ans: Out(QuestionAnswered, {"request_id": rid, "run": run,
                                                        "answer": dict(ans) if isinstance(ans, Mapping) else {}}),
            valid=lambda ans: isinstance(ans, Mapping), fallback=failed)
        if not isinstance(answer, Mapping) or not answer:
            return self._deny(call_id, NOT_ANSWERED)
        lines = []
        for n, q in enumerate(questions):
            given = answer.get(q["id"], answer.get(str(n)))
            if given is None:
                continue
            value = ", ".join(map(str, given)) if isinstance(given, (list, tuple)) else str(given)
            lines.append(f"{q['question']}: {value}" if q.get("question") else value)
        said = "; ".join(lines) or json.dumps(dict(answer))
        self._wire.answered[call_id] = one_line(said)
        return {"decision": "deny", "reason": ANSWERED.format(answer=said)}

    def on_mcp_hello(self, server: str) -> bool:
        """One relay per server name per agy process: a second is refused."""
        if server in self._relays_up:
            return False
        self._relays_up.add(server)
        return True

    def relay_parent(self) -> int | None:
        """The process whose children may open an MCP relay: agy itself
        (it starts its plugin's servers), never a command it runs."""
        return self._handle.pid if self._handle is not None else None

    async def on_mcp(self, server: str, message: Mapping[str, Any]) -> dict[str, Any] | None:
        upstream = self._upstreams.get(server)
        if upstream is None:
            return unmounted(server, message)
        params = message.get("params") if isinstance(message.get("params"), Mapping) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), Mapping) else {}
        conv = meta.get("antigravity.google/conversation_id")
        if message.get("method") == "tools/call" and upstream.server.terminal_tools and conv and conv != self.native_id:
            return {"jsonrpc": "2.0", "id": message.get("id"), "result": {"isError": True, "content": [
                {"type": "text", "text": SUBAGENT_COMMS.format(server=agy_server_name(server))}]}}
        answer = await upstream.send(message)
        if message.get("method") == "tools/list":
            # the tools that end a turn are in every turn: loaded up front, each first call takes one step
            # instead of three (a read of its schema, then call_mcp_tool)
            answer = always_load(answer, upstream.server.terminal_tools)
        return answer
