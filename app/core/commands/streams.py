"""Starts a long-lived process and talks to it: lines in on stdin, lines out on stdout."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Mapping, Sequence

from app.core.commands.command_log import _emit_logs
from app.core.commands.processes import process_start_ticks, reap_orphan
from app.core.commands.results import CommandResult
from app.core.commands.running import _kill_tree

# =============================================================================
# Long-lived processes: spawn_stream
# =============================================================================
#
# `run` is for a command that finishes. An agent CLI in a session is different:
# it lives across many turns, reads its input on stdin and streams one JSON
# line per event on stdout. `spawn_stream` starts such a process and hands back
# a `StreamProcess`: the shape of the runtime contract's `Launcher` /
# `ProcessHandle` (storm design ch 01 §4.6). Every process it starts is
# in its own session (so its pid is its process-group id and `terminate`
# reaches its children), is listed by `live_processes()` until it exits, and
# carries its kernel start time, so a later boot can tell "the process we
# started" from "a recycled pid" (`reap_orphan`).

#: One stdout line may be this large: a CLI can put a whole file's content in
#: one event line.
STREAM_LINE_LIMIT = 64 * 1024 * 1024
#: Stdout lines read ahead of `lines()`. Past this the pump stops reading, so a
#: slow reader holds the child back (its pipe fills) rather than growing memory.
STDOUT_QUEUE_LINES = 16
#: Stderr lines kept for `stderr_tail()`, and the most `stderr()` buffers for a
#: slow reader before it drops lines. Stderr is always drained, whatever the
#: caller reads, so a chatty child can never block on a full pipe.
STDERR_TAIL_LINES = 200
STDERR_QUEUE_LINES = 1000
#: Bytes of one stderr line that are kept; the rest of a longer line is cut.
STDERR_LINE_KEEP = 4096
#: How long the pipes may stay open after the process exited. They close when
#: their last holder exits; past this, a helper that left the process group
#: (a daemon) is holding them, and this side closes them instead.
PIPE_CLOSE_GRACE_S = 1.0
_STREAM_END = object()


class LineTooLong(ValueError):
    """A stdout line exceeded `STREAM_LINE_LIMIT`: the stream can't be trusted
    past it, so the caller should treat it as a protocol failure."""


@dataclass(frozen=True)
class LiveProcess:
    pid: int
    start_ticks: int | None
    label: str
    argv0: str
    started_at: str


_LIVE: dict[int, "StreamProcess"] = {}


def live_processes() -> list[LiveProcess]:
    """Every `spawn_stream` process of this server that has not exited yet."""
    return [p.info for p in _LIVE.values()]


class _StreamProtocol(asyncio.subprocess.SubprocessStreamProtocol):
    """asyncio's own protocol, plus two signals it doesn't give: the moment
    the process exits, and the moment stdout and stderr have both closed.
    `Process.wait()` can't be used for the first: a wait that is already
    pending when the process exits is only woken once every pipe has closed,
    which a helper holding the pipe can put off for ever."""

    def __init__(self, *, limit: int, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(limit=limit, loop=loop)
        self.exited: asyncio.Future = loop.create_future()
        self.output_closed: asyncio.Future = loop.create_future()
        self._open_outputs = {1, 2}

    def process_exited(self) -> None:
        super().process_exited()
        if not self.exited.done():
            self.exited.set_result(None)

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        super().pipe_connection_lost(fd, exc)
        self._open_outputs.discard(fd)
        if not self._open_outputs and not self.output_closed.done():
            self.output_closed.set_result(None)


class StreamProcess:
    """One long-lived child process. Build it with `spawn_stream`.

    Stdout and stderr each have one reader task of their own. `lines()` has
    one consumer. `wait()` returns once the process has exited and its pipes
    have closed, or `PIPE_CLOSE_GRACE_S` after the exit if a helper that left
    the group still holds them. `terminate()` gives the output up and always
    returns. `write` raises `BrokenPipeError` / `ConnectionResetError` once the
    child is gone.
    """

    def __init__(self, proc: asyncio.subprocess.Process, transport: asyncio.SubprocessTransport,
                 protocol: _StreamProtocol, *, label: str, argv: list[str],
                 cwd: str, ts: str, started: float) -> None:
        self._proc = proc
        self._transport = transport
        self._protocol = protocol
        self._argv = argv
        self._cwd = cwd
        self._ts = ts
        self._started = started
        self._lines_taken = False
        self._stderr_taken = False
        self._stderr_tail: deque[bytes] = deque(maxlen=STDERR_TAIL_LINES)
        self._stderr_queue: asyncio.Queue = asyncio.Queue(maxsize=STDERR_QUEUE_LINES)
        self._stdout_queue: asyncio.Queue = asyncio.Queue(maxsize=STDOUT_QUEUE_LINES)
        self._discarding = False
        self.stderr_dropped = 0
        self.pid = proc.pid
        self.label = label
        self.start_ticks = process_start_ticks(proc.pid)
        self.info = LiveProcess(pid=proc.pid, start_ticks=self.start_ticks, label=label,
                                argv0=argv[0], started_at=ts)
        self._pump = asyncio.create_task(self._pump_stdout(), name=f"stdout:{label}")
        self._drainer = asyncio.create_task(self._drain_stderr(), name=f"stderr:{label}")
        self._exit = asyncio.create_task(self._watch_exit(), name=f"exit:{label}")

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    async def write(self, data: bytes) -> None:
        stdin = self._proc.stdin
        if stdin is None or stdin.is_closing():
            raise BrokenPipeError(f"{self.label}: stdin is closed")
        stdin.write(data)
        await stdin.drain()

    async def close_stdin(self) -> None:
        """End of input: a CLI that reads stdin to the end finishes its turn
        and exits."""
        stdin = self._proc.stdin
        if stdin is not None and not stdin.is_closing():
            stdin.close()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                await stdin.wait_closed()

    async def lines(self) -> AsyncIterator[bytes]:
        """Stdout, one line at a time, without its newline. A last line with
        no newline is still yielded."""
        if self._lines_taken:
            raise RuntimeError(f"{self.label}: stdout already has a reader")
        self._lines_taken = True
        while True:
            item = await self._stdout_queue.get()
            if item is _STREAM_END:
                return
            if isinstance(item, LineTooLong):
                raise item
            yield item

    async def stderr(self) -> AsyncIterator[bytes]:
        """Stderr lines as they arrive. A reader that falls more than
        `STDERR_QUEUE_LINES` behind loses lines (counted in `stderr_dropped`)
        rather than ever stalling the child."""
        if self._stderr_taken:
            raise RuntimeError(f"{self.label}: stderr already has a reader")
        self._stderr_taken = True
        while True:
            item = await self._stderr_queue.get()
            if item is _STREAM_END:
                return
            yield item

    def stderr_tail(self) -> str:
        """The last `STDERR_TAIL_LINES` stderr lines, for an error message."""
        return b"\n".join(self._stderr_tail).decode(errors="replace")

    async def wait(self) -> int:
        return await asyncio.shield(self._exit)

    async def signal(self, sig: int) -> None:
        """Send `sig` to the process itself (not its group), e.g. SIGINT to
        stop a turn. Nothing happens once it has exited."""
        if self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.send_signal(sig)

    async def terminate(self, grace_s: float) -> int:
        """SIGTERM to the whole process group, SIGKILL after `grace_s`, and
        reap; then stop whatever is still left in its session (helpers of a
        CLI that had already exited, its MCP servers). Idempotent: an exited
        process just returns its code."""
        self._give_up_output()
        if self._proc.returncode is None:
            _signal_group(self.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(asyncio.shield(self._exit), timeout=grace_s)
            except asyncio.TimeoutError:
                _signal_group(self.pid, signal.SIGKILL)
        code = await asyncio.shield(self._exit)
        # Through pidfds, by session and start time: never a reused pid. This
        # server started the session's leader itself, so the session is its own.
        await reap_orphan(self.pid, self.start_ticks, belongs=lambda _pid: True, grace_s=grace_s)
        return code

    def _give_up_output(self) -> None:
        """Switch the pump to discarding and free it if it waits on the queue,
        so the pipe drains to its end whatever the reader does."""
        self._discarding = True
        while not self._stdout_queue.empty():
            self._stdout_queue.get_nowait()

    async def _pump_stdout(self) -> None:
        stdout = self._proc.stdout
        try:
            while True:
                try:
                    line = await stdout.readuntil(b"\n")
                except asyncio.IncompleteReadError as exc:
                    if exc.partial:
                        await self._deliver(exc.partial)
                    return
                except asyncio.LimitOverrunError:
                    await self._deliver(LineTooLong(
                        f"{self.label}: a stdout line is longer than {STREAM_LINE_LIMIT} bytes"))
                    self._discarding = True
                    while await stdout.read(1 << 16):
                        pass
                    return
                await self._deliver(line[:-1])
        finally:
            if self._discarding and self._stdout_queue.full():
                # Nobody is reading: make room for the end marker only, so a
                # queued LineTooLong still reaches a reader that comes back.
                self._stdout_queue.get_nowait()
            await self._stdout_queue.put(_STREAM_END)

    async def _deliver(self, item: object) -> None:
        if not self._discarding:
            await self._stdout_queue.put(item)

    async def _drain_stderr(self) -> None:
        stream = self._proc.stderr
        try:
            while True:
                try:
                    line = await stream.readuntil(b"\n")
                except asyncio.IncompleteReadError as exc:
                    if exc.partial:
                        self._keep_stderr(exc.partial)
                    return
                except asyncio.LimitOverrunError as exc:
                    # Keep the stream moving: discard the oversized chunk.
                    self._keep_stderr(await stream.readexactly(exc.consumed))
                    continue
                self._keep_stderr(line[:-1])
        finally:
            if self._stderr_queue.full():
                self._stderr_queue.get_nowait()
                self.stderr_dropped += 1
            self._stderr_queue.put_nowait(_STREAM_END)

    def _keep_stderr(self, line: bytes) -> None:
        line = line[:STDERR_LINE_KEEP]
        self._stderr_tail.append(line)
        try:
            self._stderr_queue.put_nowait(line)
        except asyncio.QueueFull:
            self.stderr_dropped += 1

    async def _watch_exit(self) -> int:
        try:
            await self._protocol.exited
            try:
                await asyncio.wait_for(asyncio.shield(self._protocol.output_closed), PIPE_CLOSE_GRACE_S)
            except asyncio.TimeoutError:
                # A helper outside the group holds the pipes. Closing this side
                # ends both readers: what was already read still reaches them.
                self._transport.close()
            return self._proc.returncode
        finally:
            # The pid is free from the exit on; a new process may hold it now.
            if _LIVE.get(self.pid) is self:
                del _LIVE[self.pid]
            code = self._proc.returncode if self._proc.returncode is not None else -1
            loop = asyncio.get_running_loop()
            result = CommandResult(argv=self._argv, returncode=code, output="",
                                   duration_seconds=loop.time() - self._started)
            # A stream carries prompts and answers, so only the command line and
            # exit status reach the log.
            _emit_logs(ts=self._ts, label=self.label, argv=self._argv, cwd=self._cwd,
                       result=result, log_path=None, log_output=False)


def _signal_group(pid: int, sig: int) -> None:
    """Signal the process group `pid` leads; ProcessLookupError means it is
    already gone, which is the outcome wanted."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


async def spawn_stream(
    argv: Sequence[str],
    *,
    cwd: str | Path,
    env: Mapping[str, str],
    label: str,
) -> StreamProcess:
    """Start a long-lived process with pipes on stdin, stdout and stderr.

    `env` is the child's whole environment (nothing is inherited), and `argv`
    never carries a prompt: input goes over `write`. Raises FileNotFoundError
    when the binary is missing. If the caller is cancelled while the process
    starts, the process is killed before the cancellation travels on.
    """
    if not argv:
        raise ValueError("argv must be non-empty")
    argv_list = [str(a) for a in argv]
    ts = datetime.now(timezone.utc).isoformat()
    loop = asyncio.get_running_loop()
    started = loop.time()
    # asyncio.create_subprocess_exec, with the protocol that reports the exit.
    transport, protocol = await loop.subprocess_exec(
        lambda: _StreamProtocol(limit=STREAM_LINE_LIMIT, loop=loop),
        *argv_list,
        cwd=str(cwd),
        env=dict(env),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    proc = asyncio.subprocess.Process(transport, protocol, loop)
    try:
        handle = StreamProcess(proc, transport, protocol, label=label, argv=argv_list, cwd=str(cwd),
                               ts=ts, started=started)
    except BaseException:
        _kill_tree(proc)
        await asyncio.shield(protocol.exited)
        raise
    _LIVE[handle.pid] = handle
    return handle
