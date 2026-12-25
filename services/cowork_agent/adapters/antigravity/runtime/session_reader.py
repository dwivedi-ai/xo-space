"""Reads what agy prints and turns it into events: the reading half of a session."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Mapping

from services.cowork_agent.adapters.antigravity.runtime import session_values
from services.cowork_agent.adapters.antigravity.runtime.account import agy_error, is_quota
from services.cowork_agent.adapters.antigravity.runtime.session_values import (
    FOLLOW_EVERY_S, KILL_GRACE_S, NOT_STARTED, THINKING_POLL_S,
)
from services.cowork_agent.adapters.antigravity.runtime.transcript import Tail, transcript_file
from services.cowork_agent.adapters.antigravity.runtime.wire import DENIED, Out
from services.cowork_agent.adapters.contract import (
    Error, ProcessHandle, RateLimit, RunStarted, RuntimeFailure, SessionClosed, SessionIdle, TextDone,
    ThinkingDone, TurnFinished, Usage,
)
from utils.commands import LineTooLong

log = logging.getLogger("services.cowork_agent.adapters.antigravity.runtime.session")


def _step_of(block_id: str) -> int:
    """The step index ending a root text block's id (``<turn>:<step>``)."""
    tail = block_id.rpartition(":")[2]
    return int(tail) if tail.isdigit() else -1


class SessionReader:
    """What ``AgySession`` does with agy's output, its transcript and its end."""

    # ── the reader ───────────────────────────────────────────────────────

    async def _read(self, handle: ProcessHandle) -> None:
        failure: Out | None = None
        try:
            async for raw in handle.lines():
                await self._dispatch(raw)
        except LineTooLong as exc:
            failure = Out(Error, {"code": "protocol", "message": str(exc), "fatal": True})
            self._planned = None
            await handle.terminate(KILL_GRACE_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a reader bug must still end the process cleanly
            log.exception("agy session %s: the reader failed", self.id)
            failure = Out(Error, {"code": "protocol", "message": f"reading agy's output failed: {exc}",
                                  "fatal": True})
            self._planned = None
            await handle.terminate(KILL_GRACE_S)
        code = await handle.wait()
        await self._process_ended(handle, code, failure)

    async def _dispatch(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            await self._deliver(self._wire.unknown("a line that is not JSON"))
            return
        if not isinstance(msg, dict):
            await self._deliver(self._wire.unknown("a line that is not a JSON object"))
            return
        if msg.get("event") == "init":
            if self._init is not None and not self._init.done():
                self._init.set_result(msg)
            return
        outs = self._wire.line(msg)
        if self._spec.thinking == "summary" and any(out.cls in (TextDone, Usage) for out in outs):
            await self._root_thinking(self._model_step_done(msg))
        await self._deliver(outs, raw=msg)
        for out in outs:
            if out.cls is TextDone:
                self._text_step = max(self._text_step, _step_of(out.fields["block_id"]))
        for out in outs:
            if out.cls is RunStarted and out.fields["run"] not in self._followers:
                run = out.fields["run"]
                self._followers[run] = asyncio.create_task(self._follow(run), name=f"agy-run:{self.id}:{run}")
        if any(out.cls is TurnFinished for out in outs):
            await self._turn_ended(next(o for o in reversed(outs) if o.cls is TurnFinished))

    async def _turn_ended(self, finished: Out) -> None:
        await self._check_login()
        self._refresh_usage_later()
        status = finished.fields.get("status")
        if self._mode == "plan" and status == "completed" and self._wire.pending == 0 and not self._ending:
            plan, self._plan_text = self._plan_text, None     # only a plan agy wrote for review
            if plan:
                turn = finished.fields.get("turn_id")
                self._plan_task = asyncio.create_task(self._approve_plan(turn, plan), name=f"agy-plan:{self.id}")
                return
        await self._idle_if_done()
        if self._input_open and not self._stop_seen:
            self._arm_idle_timer()             # agy's Stop hook didn't come for this turn (yet)

    def _cancel_idle_timer(self) -> None:
        if self._idle_later is not None and self._idle_later is not asyncio.current_task():
            self._idle_later.cancel()
        self._idle_later = None

    def _arm_idle_timer(self) -> None:
        """The input ends ``STOP_WAIT_S`` from now unless agy starts a turn
        first: after a turn whose Stop hook didn't come, or after the last
        sub-agent agy said was running has ended (agy wakes the root with its
        report, and that turn's own Stop then decides)."""
        self._cancel_idle_timer()
        self._idle_later = asyncio.create_task(self._idle_without_stop(), name=f"agy-idle:{self.id}")

    async def _idle_without_stop(self) -> None:
        try:
            await asyncio.sleep(session_values.STOP_WAIT_S)
            if not self._wire.live_runs() and self._handle is not None and self._wire.current is None:
                await self._idle_if_done(force=True)
        finally:
            if self._idle_later is asyncio.current_task():
                self._idle_later = None

    async def _idle_if_done(self, *, force: bool = False) -> None:
        """``SessionIdle`` once agy has run every message sent to it and its
        loop has stopped with nothing left running (its ``Stop`` hook's
        ``fullyIdle``: a sub-agent still at work wakes the root again when it
        reports); ``force`` when agy's process is gone. Once per input."""
        if self._wire.pending or self._wire.current is not None or self._plan_task is not None \
                or self._carrying_plan:
            return
        if not self._input_open or not (self._loop_idle or force):
            return
        if not force and self._stop_ahead():
            return                  # the Stop heard is for a turn not read yet: that turn's end decides
        self._input_open = False
        await self._deliver([Out(SessionIdle, {})])
        if self.state in ("running", "waiting_host"):
            self.state = "idle"

    async def _read_stderr(self, handle: ProcessHandle) -> None:
        async for line in handle.stderr():
            text = line.decode(errors="replace").rstrip()
            self._stderr.append(text)
            error = agy_error(text)
            if error is not None and is_quota(error):
                await self._deliver([Out(RateLimit, {"status": "limited", "window": None})])

    async def _process_ended(self, handle: ProcessHandle, code: int | None, failure: Out | None) -> None:
        """One agy process is gone. Asked for (an interrupt, a restart): the
        session goes on, and the next send starts agy again. Otherwise the
        session ends."""
        if handle is not self._handle:
            return
        if self._stderr_task is not None:
            done, _ = await asyncio.wait({self._stderr_task}, timeout=KILL_GRACE_S)
            if not done:
                await _cancel_and_wait(self._stderr_task, KILL_GRACE_S)
        if self._init is not None and not self._init.done():
            self._init.set_exception(RuntimeFailure("process_died", f"agy exited (code {code}) before it started"
                                                    + self._stderr_tail(), retryable=True))
        planned = self._planned if failure is None else None
        self._handle = None
        if planned in ("interrupted", "restart", "plan"):
            outs = self._wire.close_turn("interrupted", None) if self._wire.current is not None else []
            outs += self._wire.cancel_tools(root_only=True)
            dropped = self._wire.pending_turns()
            outs += self._wire.never_started(NOT_STARTED)
            self._contexts.clear()
            outs += self._wire.end_live_runs("stopped with agy's process")
            await self._deliver(outs)
            self._process_done.set()
            if planned == "interrupted" or dropped:     # a restart is for the send that follows it
                await self._idle_if_done(force=True)
            return
        self._process_done.set()
        if planned == "start_failed" or not self._started:
            return
        await self._ended(code, failure, reason=self._end_reason or "process_died")

    async def _ended(self, code: int | None, failure: Out | None, *, reason: str) -> None:
        """The session is over: release everything, report it, end events()."""
        if self._ending:
            return
        for task in list(self._held):
            task.cancel()
        quiet = reason in ("closed", "interrupted")
        tail = self._stderr_tail()
        async with self._emit_lock:
            if self._ending:
                return
            turn = self._wire.current_turn
            outs: list[Out] = []
            if failure is not None:
                outs.append(Out(failure.cls, {**failure.fields, "turn_id": turn}))
            elif reason == "process_died":
                outs.append(Out(Error, {"code": "process_died", "fatal": True, "retryable": True, "turn_id": turn,
                                        "message": f"agy exited unexpectedly with code {code}{tail}"}))
            if self._wire.current is not None:
                outs += self._wire.close_turn("interrupted" if quiet else "failed",
                                              None if quiet else f"agy exited ({code})")
            outs += self._wire.cancel_tools()
            outs += self._wire.end_live_runs("the session's process ended")
            outs.append(Out(SessionClosed, {"reason": reason, "exit_code": code}))
            self._ending = True
            self._tail.extend(self._stamp(out) for out in outs)
        self.state = "closed" if reason == "closed" else "failed"
        self._finished.set()
        if reason != "closed":                    # close() releases after it; a crash must too
            self._release_task = self._release_task or asyncio.ensure_future(self._release_now())

    async def _write(self, data: bytes) -> None:
        handle = self._handle
        if handle is None:
            raise RuntimeFailure("process_died", "agy is not running")
        async with self._write_lock:
            try:
                await handle.write(data)
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise RuntimeFailure("process_died", "agy's input is closed: the process has ended") from exc

    def _model_step_done(self, msg: Mapping[str, Any]) -> int | None:
        """The index of the root's model step this line finishes, if it does."""
        s = msg.get("step_update")
        if msg.get("event") != "step_update" or not isinstance(s, Mapping) or s.get("step_type") != "agent_response":
            return None
        if s.get("state") not in ("DONE", "ERROR") or s.get("conversation_id") not in (None, self.native_id):
            return None
        return s.get("step_index") if isinstance(s.get("step_index"), int) else None

    async def _root_thinking(self, step: int | None = None) -> None:
        """agy prints no thinking: it is read per step from the
        conversation's transcript once the step is done (emulated), before
        the step's text is passed on, since the presenter takes a text block
        that more thinking follows for narration, not the answer. A finished
        step (``step``) waits up to THINKING_WAIT_S for its entry. Thinking
        that only turns up after its step's text, or a later step's, is
        dropped: shown there, it would turn the answer into narration. A
        later step's entry, read early (this reader lags agy), waits for its
        own step."""
        if self._thinking_tail is None:
            return
        tail, entries = self._thinking_tail, self._thinking_ahead
        loop = asyncio.get_running_loop()
        deadline = loop.time() + session_values.THINKING_WAIT_S
        while True:
            entries += await asyncio.to_thread(tail.read)
            if step is None or any(e["step_index"] >= step for e in entries) or loop.time() >= deadline:
                break
            await asyncio.sleep(THINKING_POLL_S)
        if step is None:
            due, self._thinking_ahead = entries, []
        else:
            due = [e for e in entries if e["step_index"] <= step]
            self._thinking_ahead = [e for e in entries if e["step_index"] > step]
        outs = []
        for entry in due:
            thinking = entry.get("thinking")
            if entry["step_index"] <= self._text_step:
                continue
            if entry.get("type") == "PLANNER_RESPONSE" and isinstance(thinking, str) and thinking.strip():
                lines = tuple(line.strip() for line in thinking.strip().splitlines() if line.strip())[:20]
                outs.append(Out(ThinkingDone, {"block_id": f"{self.native_id}:{entry['step_index']}:t",
                                               "duration_ms": None, "steps": lines}))
        await self._deliver(outs)

    async def _follow(self, run: str) -> None:
        """A sub-agent's steps, from its own transcript as agy writes it: agy
        doesn't stream them. Its last model turn with no tool call is its end."""
        tail = Tail(await asyncio.to_thread(transcript_file, run))
        detail = self._spec.runs_detail
        calls: dict[int, str] = {}
        try:
            while run in self._wire.live_runs() and not self._ending:
                outs: list[Out] = []
                last_tool: str | None = None
                for step in await asyncio.to_thread(tail.read):
                    index, kind = step["step_index"], step.get("type")
                    if kind == "PLANNER_RESPONSE":
                        tokens = step.get("output_tokens")
                        self._wire.run_tokens(run, tokens if isinstance(tokens, int) else 0)
                        tool_calls = [c for c in step.get("tool_calls") or () if isinstance(c, Mapping)]
                        if tool_calls:
                            last_tool = str(tool_calls[-1].get("name") or "tool")
                        for n, call in enumerate(tool_calls, start=1):
                            calls[index + n] = f"{run}:{index + n}"
                            if detail != "lifecycle":
                                args = call.get("args") if isinstance(call.get("args"), Mapping) else {}
                                outs += self._wire.tool_started(calls[index + n], str(call.get("name") or "tool"),
                                                                args, self._wire.current_turn, run)
                        content = step.get("content") if isinstance(step.get("content"), str) else ""
                        if detail == "text" and content.strip():
                            outs.append(Out(TextDone, {"block_id": f"{run}:{index}", "text": content.strip(),
                                                       "run": run}))
                        if not tool_calls and step.get("status") == "DONE":
                            outs += self._wire.finish_run(run, "completed", content.strip() or None)
                    elif kind == "GENERIC" and index in calls and step.get("status") in ("DONE", "ERROR"):
                        call_id = calls.pop(index)
                        error = str(step.get("error") or "")
                        status = "ok" if step.get("status") == "DONE" else \
                            "denied" if call_id in self._wire.denied or DENIED.match(error.strip('"')) else "error"
                        outs += self._wire.tool_finished(call_id, status, None)
                if outs and run in self._wire.live_runs():
                    outs += self._wire.run_progress(run, last_tool)
                await self._deliver(outs)
                if run not in self._wire.live_runs():
                    if not self._wire.live_runs() and self._wire.current is None and self._input_open:
                        self._arm_idle_timer()            # agy wakes the root with the report, or the input ends
                    break
                await asyncio.sleep(FOLLOW_EVERY_S)
        finally:
            self._followers.pop(run, None)


async def _cancel_and_wait(task: asyncio.Task, timeout: float) -> None:
    if not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=timeout)
