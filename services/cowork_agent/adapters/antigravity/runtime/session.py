"""One agy session: an ``agy`` stream-json process for its conversation,
and the socket XO's plugin reaches it through (storm ch 04 §1–§9).

agy has no control channel. What the runtime needs from inside agy comes
through XO's plugin (``install.py``): its hook asks the runtime about every
tool call of the session and of its sub-agents, adds the role's prompt when
the conversation starts and the turn's hidden context before each turn, and
says when agy's loop has nothing left running; its MCP relay hands every
comms and Composio message to the runtime, which makes the HTTP call with
the token. Terminal comms tools are a prompt note, as on codex: ending the
turn after one would end a thread's turn at its opening checklist (seen
live).

Answers, by mode (the way claude's modes would, §0.70; ``auto`` is trusted, as
codex's is):

* every mode: agy's bookkeeping between its own agents and writes into its
  own folder for the conversation are approved; a file-tool write to a
  protected path (XO's, git's, any agent's project config, ``.agents/**``
  included) is refused; a sub-agent never talks through comms; agy's own
  permission tools are told to just try the action;
* a coordinator: everything else reaches the host (core's read-only policy);
* ``auto`` (and ``bypass``): everything else runs, nobody asked; an MCP tool
  of a server that isn't auto-approved still reaches the host;
* ``accept_edits``: the session's own edits in its folder run; the rest
  reaches the host;
* ``plan``: agy's plan mode; no file changes until XO's plan approval;
* ``ask``, ``deny_unasked``: the host.

agy exits on an interrupt, and takes model, effort and plan mode only on its
command line, so this session outlives its processes: the next send starts
agy again on the same conversation (``--conversation``). A process that ends
when nothing asked it to ends the session: the final events are
``TurnFinished``, ``ToolFinished(cancelled)``, ``RunFinished(stopped)``,
``Error``, then ``SessionClosed``, and the engine resumes by native id.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping

import httpx

from services.cowork_agent.adapters.antigravity.lifecycle.login import login_fingerprint
from services.cowork_agent.adapters.antigravity.runtime import argv as a
from services.cowork_agent.adapters.antigravity.runtime import procs
from services.cowork_agent.adapters.antigravity.runtime import session_values
from services.cowork_agent.adapters.antigravity.runtime.account import UsageGuard, Window, window_name
from services.cowork_agent.adapters.antigravity.runtime.env import session_env
from services.cowork_agent.adapters.antigravity.runtime.hooks import HookServer
from services.cowork_agent.adapters.antigravity.runtime.install import agy_server_name
from services.cowork_agent.adapters.antigravity.runtime.mcp_relay import Upstream
from services.cowork_agent.adapters.antigravity.runtime.session_hooks import HookAnswers
from services.cowork_agent.adapters.antigravity.runtime.session_reader import SessionReader, _cancel_and_wait
from services.cowork_agent.adapters.antigravity.runtime.session_values import (
    COMMS_START_TIMEOUT_S, CONTEXTS_KEPT, DENIED_KINDS, DENIED_TOOLS, DENY_NOTE, EVENT_QUEUE_SIZE, HOST_ERROR,
    KILL_GRACE_S, PLAN_APPROVED, READER_DRAIN_S, START_TIMEOUT_S, STDERR_KEEP_LINES,
)
from services.cowork_agent.adapters.antigravity.runtime.transcript import Tail, transcript_file
from services.cowork_agent.adapters.antigravity.runtime.wire import Out, Wire
from services.cowork_agent.adapters.contract import (
    Effort, Error, Event, Host, ModelInfo, Notice, PermissionDecision, PermissionRequest, PermissionRequested,
    PermissionResolved, ProcessHandle, RateLimit, RuntimeFailure, SessionSpec, SessionStarted, SupportItem,
    SupportReport, TurnFinished, TurnStarted, UserInput,
)
from services.cowork_agent.adapters.kept_check import saved_only
from utils.passed_on import pass_on

from services.cowork_agent.adapters.antigravity.runtime.session_reader import _step_of  # noqa: F401
from services.cowork_agent.adapters.antigravity.runtime.session_values import (  # noqa: F401
    AGY_DECIDES, ANSWERED, COORDINATOR_ADDENDUM, DEFAULT_DENY, DEFINE_REFUSED, FOLLOW_EVERY_S, NOT_ANSWERED,
    NOT_STARTED, PERMISSION_TOOL, PLAN_ONLY, PROTECTED, SERVERS_NOTE, SUBAGENT_COMMS, SUBAGENT_NOTE,
    TERMINAL_NOTE, THINKING_POLL_S, UNPLACED, _WITHDRAWN, WRITES,
)

#: Names that are set as well as read. They live in the file that owns them, and reading or setting one here
#: reads or sets it there.
pass_on(__name__, {
    session_values: ("STOP_WAIT_S", "THINKING_WAIT_S"),
})

log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class AgySession(SessionReader, HookAnswers):
    """``contract.Session`` on agy."""

    def __init__(self, *, session_id: str, spec: SessionSpec, report: SupportReport, host: Host, binary: str,
                 folder: Path, guard: UsageGuard, prepare: Callable[[], Any] | None = None,
                 usage_refresh: Callable[[], Any] | None = None,
                 models: Callable[[], Any] | None = None) -> None:
        self._models = models
        self.id = session_id
        self.native_id = ""
        self.report = report
        self.state = "starting"
        self.cli_version: str | None = None
        self.model: str | None = spec.model
        self._spec = spec
        self._mode: str = spec.permissions.mode
        self._effort: str | None = spec.effort
        self._ran: tuple[str, str | None] | None = None    # (model, level) when agy's init named a level alias
        self._host = host
        self._binary = binary
        self._folder = folder
        self._guard = guard
        self._prepare = prepare                  # XO's plugin in place and listed, before each process
        self._usage_refresh = usage_refresh
        self._coordinator = spec.orchestration == "coordinator"
        self._denied_kinds = frozenset(k for ref in spec.tools.deny for k in DENIED_KINDS.get(ref, ()))
        self._denied_tools = frozenset(t for ref in spec.tools.deny for t in DENIED_TOOLS.get(ref, ()))
        self._servers = {s.name: s for s in spec.mcp_servers}
        self._wire = Wire(cwd=spec.cwd, runs_detail=spec.runs_detail,
                          servers=tuple(agy_server_name(m.name) for m in spec.mcp_servers))
        self._seq = 0
        self._queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=EVENT_QUEUE_SIZE)
        self._bootstrap: deque[Event] = deque()
        self._early: list[Out] = []              # what agy said before SessionStarted could go out
        self._input_open = False                 # a turn or a send since the last SessionIdle
        self._loop_idle = False                  # agy's Stop hook said its loop ended with nothing running
        self._stop_seen = False                  # agy's Stop hook came for the current turn
        # Root Stop hooks and root turn ends seen in this process. The hook comes on its own channel, so it
        # can overtake the output before it: more Stops than turn ends means a turn agy has started is still
        # unread, and its Stop speaks for that turn, not for the one already over.
        self._stops_heard = 0
        self._turns_read = 0
        self._carrying_plan = False              # an approved plan's message is on its way
        self._tail: list[Event] = []
        self._finished = asyncio.Event()
        self._emit_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._consumer = False
        self._handle: ProcessHandle | None = None
        self._reader: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._stderr: deque[str] = deque(maxlen=STDERR_KEEP_LINES)
        self._init: asyncio.Future | None = None
        self._planned: str | None = None         # why the current process is being stopped, when it is
        self._process_done: asyncio.Event = asyncio.Event()
        self._process_done.set()
        self._sent_in_process = 0
        self._restart = False                    # model, effort or plan mode changed: a new process next send
        self._server: HookServer | None = None
        self._http: httpx.AsyncClient | None = None
        self._upstreams: dict[str, Upstream] = {}
        self._relays_up: set[str] = set()
        self._held: set[asyncio.Task] = set()     # host calls in flight
        self._session_allowed: set[str] = set()
        self._contexts: dict[str, deque[str | None]] = {}
        self._notes: list[str] = []
        self._plan_text: str | None = None
        self._plan_task: asyncio.Task | None = None
        self._watchdog: asyncio.Task | None = None
        self._followers: dict[str, asyncio.Task] = {}
        self._idle_later: asyncio.Task | None = None
        self._usage_task: asyncio.Task | None = None
        self._thinking_tail: Tail | None = None
        self._text_step = -1        # the conversation's latest step whose text has been passed on
        self._thinking_ahead: list[dict[str, Any]] = []     # transcript entries of steps not finished yet
        self._fingerprint: str | None = None
        self._rate: tuple[str, str | None] | None = None     # the limited window last reported (name, reset)
        self._end_reason: str | None = None
        self._ending = False
        self._closing: asyncio.Task | None = None
        self._started = False
        self._release_task: asyncio.Task | None = None

    # ── start ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Open the socket, start agy on the conversation, and wait for its
        ``init``. Raises RuntimeFailure and leaves nothing behind when it
        can't."""
        try:
            await self._attach()
        except BaseException:
            await self._discard()
            raise
        async with self._emit_lock:
            early, self._early = self._early, []
            for out in [Out(SessionStarted, {"model": self.model, "cwd": self._spec.cwd,
                                             "cli_version": self.cli_version}), *early]:
                self._bootstrap.append(self._stamp(out))
            self._started = True
        self.state = "idle"

    async def _attach(self) -> None:
        spec = self._spec
        if not await asyncio.to_thread(os.path.isdir, spec.cwd):
            raise self._missing_cwd()
        self._fingerprint = await asyncio.to_thread(login_fingerprint)
        self._server = HookServer(self._folder, self, label=f"agy session {self.id}")
        await self._server.start()
        if spec.mcp_servers:
            self._http = httpx.AsyncClient()
            self._upstreams = {s.name: Upstream(s, self._http) for s in spec.mcp_servers}
        await self._launch(spec.resume)
        if spec.thinking == "summary":
            path = await asyncio.to_thread(transcript_file, self.native_id)
            self._thinking_tail = await asyncio.to_thread(Tail(path).skip_to_end)

    async def _row(self, model: str | None) -> ModelInfo | None:
        """agy's listed model that ``model`` is, or is an alias of (None when agy's list can't be read)."""
        if not (model and self._models):
            return None
        try:
            listed = await self._models()
        except RuntimeFailure:
            return None
        return next((m for m in listed if model == m.id or model in m.aliases), None)

    def _missing_cwd(self) -> RuntimeFailure:
        return RuntimeFailure("spec_refused", f"the session's folder {self._spec.cwd} doesn't exist; recreate it, "
                                              "or open the session with a folder that exists")

    async def _launch(self, resume: str | None) -> None:
        """One agy process on the conversation (``resume``), up to its
        ``init``. XO restores its plugin first if anything changed it. A
        failure after spawning ends that process."""
        spec = self._spec
        if self._prepare is not None:
            await self._prepare()
        env = await asyncio.to_thread(session_env, spec_env=spec.env, socket=self._server.path if self._server
                                      else None, label=f"agy session {self.id}",
                                      coordinator=spec.replaced_when_full)
        schema_file = await asyncio.to_thread(self._schema_file)
        model = self.model or spec.model
        row = await self._row(model)
        command = a.argv(self._binary, spec, mode=self._mode, resume=resume, model=model, effort=self._effort,
                         schema_file=schema_file, aliases=row.aliases if row else None,
                         default_effort=row.default_effort if row else None)
        loop = asyncio.get_running_loop()
        self._init = loop.create_future()
        self._planned = None
        self._sent_in_process = 0
        self._stops_heard = self._turns_read = 0
        try:
            handle = await self._host.launcher.spawn(command, cwd=spec.cwd, env=env, label=f"storm agy {self.id}")
        except OSError as exc:
            if not await asyncio.to_thread(os.path.isdir, spec.cwd):
                raise self._missing_cwd() from None
            raise RuntimeFailure("cli_missing", f"the agy CLI can't be started ({self._binary}: "
                                                f"{exc.strerror or exc}); install it, or point AGY_CLI_PATH at an "
                                                "executable agy") from exc
        self._handle = handle
        self._process_done = asyncio.Event()
        self._stderr.clear()
        self._relays_up.clear()                   # this process's relays check in afresh
        self._reader = asyncio.create_task(self._read(handle), name=f"agy-reader:{self.id}")
        self._stderr_task = asyncio.create_task(self._read_stderr(handle), name=f"agy-stderr:{self.id}")
        try:
            if self._closing is not None or self._finished.is_set():
                raise RuntimeFailure("process_died", f"session {self.id} was closed while agy started")
            try:
                init = await asyncio.wait_for(asyncio.shield(self._init), START_TIMEOUT_S)
            except asyncio.TimeoutError as exc:
                raise RuntimeFailure("timeout", f"agy didn't start within {START_TIMEOUT_S:g} s"
                                     + self._stderr_tail(), retryable=True) from exc
            conversation = init.get("conversation_id")
            if not isinstance(conversation, str) or not conversation:
                raise RuntimeFailure("protocol", "agy started without a conversation id" + self._stderr_tail())
            if resume and conversation != resume:
                # agy starts a new, empty conversation for an id it doesn't have:
                # carrying on would lose the session's history without a word.
                raise RuntimeFailure("session_not_found", f"agy has no conversation {resume}; XO can replace it "
                                                          "only if no input was ever submitted")
            if self._closing is not None or self._finished.is_set():
                raise RuntimeFailure("process_died", f"session {self.id} was closed while agy started")
        except BaseException:
            self._planned = "start_failed"
            await handle.terminate(KILL_GRACE_S)
            await self._await_reader()
            raise
        self.native_id = conversation
        self._wire.conversation = conversation
        details = init.get("init") if isinstance(init.get("init"), Mapping) else {}
        if isinstance(details.get("model"), str) and details["model"]:
            self.model = details["model"]
        if row is None and self.model:
            with saved_only():                  # an unpinned session: agy's list as already read, never a probe
                row = await self._row(self.model)
        self._ran = (row.id, row.aliases[self.model]) if row and self.model in row.aliases else None

    def _schema_file(self) -> str | None:
        if self._spec.output_schema is None:
            return None
        self._folder.mkdir(parents=True, exist_ok=True)
        path = self._folder / "schema.json"
        path.write_text(json.dumps(self._spec.output_schema), encoding="utf-8")
        return str(path)

    def _stderr_tail(self) -> str:
        tail = " | ".join(list(self._stderr)[-5:])[:500]
        return f": {tail}" if tail else ""

    async def _discard(self) -> None:
        """Undo a start that failed: the process, the tasks, the socket."""
        self._end_reason = "start_failed"
        self._planned = self._planned or "start_failed"
        if self._handle is not None:
            await self._handle.terminate(KILL_GRACE_S)
        for task in (self._reader, self._stderr_task):
            if task is not None:
                await _cancel_and_wait(task, READER_DRAIN_S)
        await self._release()
        self.state = "failed"

    async def _release(self) -> None:
        """Socket, HTTP client, followers, the usage probe, the folder: once.
        A second caller waits for the first one's release to finish."""
        if self._release_task is None:
            self._release_task = asyncio.ensure_future(self._release_now())
        await asyncio.shield(self._release_task)

    async def _release_now(self) -> None:
        tasks = [*self._followers.values(), *([self._usage_task] if self._usage_task else [])]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=KILL_GRACE_S + READER_DRAIN_S)   # a usage probe's agy ends too
        if self._server is not None:
            await self._server.close()
        if self._http is not None:
            with contextlib.suppress(Exception):
                await self._http.aclose()
        await asyncio.to_thread(shutil.rmtree, self._folder, True)

    # ── events ───────────────────────────────────────────────────────────

    async def events(self) -> AsyncIterator[Event]:
        if self._consumer:
            raise RuntimeError(f"session {self.id}: events() already has a consumer")
        self._consumer = True
        while self._bootstrap:
            yield self._bootstrap.popleft()
        while True:
            if self._finished.is_set() and self._queue.empty():
                for ev in self._tail:
                    yield ev
                return
            get = asyncio.ensure_future(self._queue.get())
            done = asyncio.ensure_future(self._finished.wait())
            try:
                await asyncio.wait({get, done}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                done.cancel()
                if not get.done():
                    get.cancel()
            if get.done() and not get.cancelled():
                yield get.result()

    def _stamp(self, out: Out, raw: dict[str, Any] | None = None) -> Event:
        self._seq += 1
        fields = dict(out.fields)
        fields.setdefault("turn_id", self._wire.current_turn)
        return out.cls(session=self.id, native_id=self.native_id or None, ts=_now(), seq=self._seq,
                       raw=raw if self._spec.debug_raw else None, **fields)

    async def _deliver(self, outs: list[Out], *, raw: dict[str, Any] | None = None) -> None:
        if not outs:
            return
        async with self._emit_lock:
            if self._ending:
                return
            if not self._started:
                self._early.extend(outs)                 # SessionStarted comes first, always
                return
            for out in outs:
                if out.cls is TurnStarted:
                    self._input_open = True
                    if not self._stop_ahead():           # else this turn's Stop already came: keep what it said
                        self._loop_idle = self._stop_seen = False
                    self._plan_text = None
                    self._cancel_idle_timer()
                elif out.cls is TurnFinished:
                    self._turns_read += 1
                await self._queue.put(self._stamp(out, raw))

    def _stop_ahead(self) -> bool:
        """A Stop hook came for a turn whose output hasn't been read yet."""
        return self._stops_heard > self._turns_read

    # ── the operations core calls ────────────────────────────────────────

    def _require_live(self) -> None:
        if self.state in ("closing", "closed", "failed") or self._finished.is_set():
            raise RuntimeFailure("process_died", f"session {self.id} has ended; open it again to resume")

    async def send(self, msg: UserInput) -> str:
        """Send one message: agy runs it now, or (a turn running) as its next
        turn. Starts agy again on the conversation if it isn't running."""
        self._require_live()
        self._guard.check(self.model)
        async with self._send_lock:
            if await self._check_login():         # a fresh process takes this message (the engine recycles)
                raise RuntimeFailure("credentials_changed", "the agy login changed since this session started; "
                                     "it restarts before this message", retryable=True)
            await self._withdraw_plan(end_input=False)        # the person moved on before deciding it
            if self._handle is not None and self._planned is not None:
                await self._process_done.wait()               # a stop is under way: the next process takes this
            if self._handle is None or (self._restart and self._wire.current is None and not self._wire.pending):
                if self._handle is not None:
                    await self._stop_process("restart", grace_s=KILL_GRACE_S)
                await self._process_done.wait()
                self._restart = False
                await self._launch(self.native_id)
            text = msg.text
            if msg.images:
                text += "".join(f"\n\n[An image is attached at {path}. Read it with your file tool.]"
                                for path in msg.images)
            notes, self._notes = self._notes, []
            context = "\n\n".join([*notes, *([msg.context] if msg.context else [])]) or None
            if context:
                if len(self._contexts) > CONTEXTS_KEPT:      # agy never asked for these: start afresh
                    self._contexts.clear()
                self._contexts.setdefault(text, deque()).append(context)
            turn_id = self._wire.expect_turn(msg.origin)
            self._input_open = True
            try:
                await self._write(a.user_line(text))
            except BaseException:
                self._wire.drop_expected(turn_id)
                self._notes = notes + self._notes
                raise
            self._sent_in_process += 1
            if self._sent_in_process == 1:
                self._watch_comms()
            if self.state == "idle":
                self.state = "running"
            return turn_id

    def _watch_comms(self) -> None:
        """agy starts the plugin's MCP relays at a process's first message; a
        turn whose comms never connected couldn't deliver its result, so it
        fails as retryable instead, as codex's does."""
        needed = {s.name for s in self._spec.mcp_servers if s.terminal_tools}
        if not needed or needed <= self._relays_up:
            return
        if self._watchdog is not None and not self._watchdog.done():
            self._watchdog.cancel()

        async def watch() -> None:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + COMMS_START_TIMEOUT_S
            while loop.time() < deadline:
                if needed <= self._relays_up or self._handle is None:
                    return
                await asyncio.sleep(0.2)
            missing = ", ".join(sorted(needed - self._relays_up))
            await self._deliver([Out(Error, {"code": "protocol", "retryable": True,
                                             "message": f"agy didn't start XO's relay for {missing}, so this turn "
                                                        "couldn't reach the conversation; XO will retry"})])
            await self.interrupt()

        self._watchdog = asyncio.create_task(watch(), name=f"agy-comms:{self.id}")

    async def interrupt(self, grace_s: float = 10) -> None:
        """SIGINT: agy ends the turn and its process (V8). The session stays;
        the next send starts agy again on the conversation, which remembers
        the interrupted work."""
        if self._finished.is_set() or self.state == "closing":
            return
        if self._handle is None or (self._wire.current is None and not self._wire.pending
                                    and not self._wire.live_runs()):
            await self._withdraw_plan(end_input=True)
            return
        await self._stop_process("interrupted", grace_s=grace_s, sigint=True)

    async def _stop_process(self, why: str, *, grace_s: float, sigint: bool = False) -> None:
        handle = self._handle
        if handle is None:
            return
        self._planned = why
        noted = await asyncio.to_thread(procs.descendants, handle.pid)
        if sigint:
            with contextlib.suppress(ProcessLookupError, OSError):
                await handle.signal(signal.SIGINT)
        else:
            with contextlib.suppress(Exception):
                await handle.close_stdin()
        try:
            await asyncio.wait_for(self._process_done.wait(), grace_s)
        except asyncio.TimeoutError:
            await self._deliver([Out(Notice, {"code": "interrupt_escalated" if sigint else "restart_escalated",
                                              "message": f"agy did not stop within {grace_s:g} s; its process "
                                                         "group was terminated"})])
            await handle.terminate(KILL_GRACE_S)
            await self._await_reader()
        await asyncio.to_thread(procs.stop, noted)

    async def _await_reader(self) -> None:
        handle, reader = self._handle, self._reader
        if reader is not None and not reader.done():
            done, _ = await asyncio.wait({reader}, timeout=READER_DRAIN_S)
            if not done:
                await _cancel_and_wait(reader, READER_DRAIN_S)
        if handle is not None and self._handle is handle:
            # the reader was cut off before it could say so: the process is gone all the same
            self._handle = None
            self._process_done.set()

    def running(self) -> tuple[str | None, str | None]:
        return self._ran or (self.model, self._effort)

    async def update(self, *, model: str | None = None, effort: Effort | None = None) -> SupportReport:
        """A new model or effort restarts agy on the same conversation after the turn."""
        self._require_live()
        items: list[SupportItem] = []
        if model is not None and model != self.model:
            self.model = model
            self._spec = replace(self._spec, model=model)
            self._restart = True
            items.append(_item("update.model", "a restart on the same conversation", "emulated"))
        if effort is not None and effort != self._effort:
            self._effort = effort
            self._restart = True
            items.append(_item("update.effort", "a restart on the same conversation", "emulated"))
        return SupportReport(items=tuple(items))

    async def stop_run(self, run_id: str) -> None:
        raise RuntimeFailure("unsupported", "agy has no way in to stop one sub-agent; stop the session's turn "
                                            "instead, which stops its sub-agents")

    async def send_to_run(self, run_id: str, msg: UserInput) -> None:
        raise RuntimeFailure("unsupported", "messaging a sub-agent is not offered this release (§0.82)")

    async def close(self, grace_s: float = 5) -> None:
        """End agy and everything it left running, then the socket.
        Idempotent; safe while a permission is held (the wait is cancelled)."""
        if self._closing is None:
            self._closing = asyncio.create_task(self._close(grace_s), name=f"agy-close:{self.id}")
        await asyncio.shield(self._closing)

    async def _close(self, grace_s: float) -> None:
        if self._finished.is_set():
            await self._release()
            return
        self._end_reason = "closed"
        self.state = "closing"
        for task in [*self._held, *([self._plan_task] if self._plan_task else []),
                     *([self._watchdog] if self._watchdog else []), *self._followers.values(),
                     *([self._idle_later] if self._idle_later else [])]:
            task.cancel()
        handle = self._handle
        if handle is not None:
            self._planned = None
            noted = await asyncio.to_thread(procs.descendants, handle.pid)
            with contextlib.suppress(Exception):
                await handle.close_stdin()
            await handle.terminate(grace_s)
            await self._await_reader()
            await asyncio.to_thread(procs.stop, noted)
        if not self._finished.is_set():
            await self._ended(None, None, reason="closed")
        await self._release()

    # ── plans ────────────────────────────────────────────────────────────

    async def _withdraw_plan(self, *, end_input: bool) -> None:
        task = self._plan_task
        if task is None:
            return
        task.cancel()
        await asyncio.wait({task}, timeout=READER_DRAIN_S)
        self._plan_task = None
        if end_input:
            await self._idle_if_done(force=True)

    async def _approve_plan(self, turn: str | None, plan: str) -> None:
        """agy's plan mode ended its turn with a plan: ask the host to go
        ahead, as claude's plan mode does. Yes: the session leaves plan mode
        (agy starts again without it) and carries the plan out. No: the input
        ends, and the reason goes with the next one."""
        req = PermissionRequest(request_id=f"plan-{turn}", run=None, call_id=None, tool="plan", kind="plan",
                                summary="go ahead with this plan", input={"plan": plan}, cwd=self._spec.cwd,
                                plan=plan, scopes=("once",))
        try:
            await self._deliver([Out(PermissionRequested, {"request": req})])
            decision = await self._ask_host(
                lambda: self._host.decide_permission(req),
                resolved=lambda d: Out(PermissionResolved, {
                    "request_id": req.request_id,
                    "decision": d if isinstance(d, PermissionDecision)
                    else PermissionDecision(allow=False, message="the plan was withdrawn")}),
                valid=lambda d: isinstance(d, PermissionDecision),
                fallback=PermissionDecision(allow=False, message=HOST_ERROR))
            if decision.allow and not self._ending:
                self._mode = "ask"
                self._restart = True
                self._carrying_plan = True            # no idle until the plan's message is agy's
                self._plan_task = None
                try:
                    await self.send(UserInput(text=PLAN_APPROVED, origin="system"))
                finally:
                    self._carrying_plan = False
                return
            if decision.message:
                self._notes.append(DENY_NOTE.format(what="the plan", why=decision.message))
        except asyncio.CancelledError:
            raise
        except RuntimeFailure as exc:
            log.info("agy session %s: carrying out the approved plan failed (%s)", self.id, exc.message)
            await self._deliver([Out(Error, {"code": exc.code, "retryable": exc.retryable,
                                             "message": f"the approved plan couldn't start: {exc.message}"})])
        finally:
            if self._plan_task is asyncio.current_task():
                self._plan_task = None
        await self._idle_if_done(force=True)

    # ── turn boundaries ──────────────────────────────────────────────────

    async def _check_login(self) -> bool:
        """Has the person connected, disconnected or switched the agy login
        since this session started? Reported once per change; the engine
        recycles the session at its next boundary (§0.79)."""
        if self._fingerprint is None:
            return False
        now = await asyncio.to_thread(login_fingerprint)
        if now is None or now == self._fingerprint:      # None: agy gave no answer this time
            return False
        self._fingerprint = now
        await self._deliver([Out(Notice, {"code": "credentials_changed",
                                          "message": "the agy login changed since this session started; "
                                                     "recycle the session to use it"})])
        return True

    def _refresh_usage_later(self) -> None:
        """agy's usage report, read in the background (its own short agy
        process), tied to this session so a close ends it too."""
        if self._usage_refresh is None or (self._usage_task is not None and not self._usage_task.done()):
            return

        async def refresh() -> None:
            with contextlib.suppress(Exception):
                await self._usage_refresh()
                worst: Window | None = self._guard.worst(self.model)
                if worst is None:
                    return
                key = (window_name(worst), worst.resets_at)
                if worst.status == "limited" and key != self._rate:
                    self._rate = key
                    await self._deliver([Out(RateLimit, {"status": "limited", "window": window_name(worst),
                                                         "resets_at": worst.resets_at,
                                                         "utilization": worst.used})])
        self._usage_task = asyncio.ensure_future(refresh())


def _item(feature: str, mechanism: str, support: str = "native") -> SupportItem:
    return SupportItem(feature=feature, support=support, mechanism=mechanism, enforced_by="cli")


__all__ = ["AgySession", "START_TIMEOUT_S"]
