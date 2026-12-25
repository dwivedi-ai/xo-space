"""Runs a command to its end and gives back its result; stops it with its children on a timeout or cancel."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Callable, Sequence

from utils.commands.command_log import _emit_logs, _write_log
from utils.commands.results import CommandResult, _text


def spawn_detached(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> CommandResult:
    """Start a process and do not wait for it: its own session, stdio to
    /dev/null. For restart/update scripts that outlive this server. The
    result only says whether the spawn itself worked."""
    if not argv:
        raise ValueError("argv must be non-empty")
    argv_list = [str(a) for a in argv]
    try:
        subprocess.Popen(
            argv_list,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except FileNotFoundError:
        result = CommandResult(argv=argv_list, returncode=-1, output=f"{argv_list[0]} not found in PATH",
                               duration_seconds=0.0, binary_missing=True)
        _emit_logs(ts=datetime.now(timezone.utc).isoformat(), label="", argv=argv_list, cwd=cwd, result=result, log_path=None)
        return result
    except Exception as e:  # noqa: BLE001
        result = CommandResult(argv=argv_list, returncode=-1, output=f"[exception] {e}",
                               duration_seconds=0.0, exception=str(e))
        _emit_logs(ts=datetime.now(timezone.utc).isoformat(), label="", argv=argv_list, cwd=cwd, result=result, log_path=None)
        return result
    result = CommandResult(argv=argv_list, returncode=0, output="", duration_seconds=0.0)
    _emit_logs(ts=datetime.now(timezone.utc).isoformat(), label="detached", argv=argv_list, cwd=cwd, result=result, log_path=None)
    return result


#: How long a cancelled command has to exit on SIGTERM before SIGKILL.
CANCEL_GRACE_S = 2.0


async def _stop_tree(proc, grace_s: float) -> None:
    """SIGTERM to the child's process group, SIGKILL if it hasn't exited
    after ``grace_s``, then reap."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_s)
    except asyncio.TimeoutError:
        _kill_tree(proc)
        await proc.wait()


def _stop_tree_sync(proc, grace_s: float) -> None:
    """:func:`_stop_tree` for a ``subprocess.Popen``: SIGTERM to the group,
    SIGKILL to whatever is left after ``grace_s`` (or at once if this wait
    is interrupted too), then reap."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        pass
    finally:
        _kill_tree(proc)            # the leader if it ignored SIGTERM, helpers that outlived it
        proc.wait()


def _kill_tree(proc) -> None:
    """Kill the child and, on POSIX, everything it spawned.

    Both runners start each child in its own session, so its pid is also its process
    group id and one signal reaches the grandchildren too. Without that, a
    killed `npx` or `git` can leave a helper process holding the stdout pipe,
    and `communicate()` then waits for that helper instead of honouring the
    timeout (measured: 7.5 s of a 0.5 s timeout). ProcessLookupError means the
    tree is already gone, which is the outcome we wanted.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        pid = getattr(proc, "pid", None)
        if os.name == "posix" and pid:
            os.killpg(pid, signal.SIGKILL)
        else:
            proc.kill()


@contextlib.asynccontextmanager
async def streaming(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    input: bytes | None = None,
) -> AsyncIterator[asyncio.subprocess.Process]:
    """A child with stdout/stderr piped (read both); it and its children are reaped at block end; not logged."""
    if not argv:
        raise ValueError("argv must be non-empty")
    proc = await asyncio.create_subprocess_exec(
        *[str(a) for a in argv],
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=(os.name == "posix"),
    )
    try:
        if input is not None and proc.stdin is not None:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(input)
                await proc.stdin.drain()
            proc.stdin.close()
        yield proc
    finally:
        if proc.returncode is None:
            _kill_tree(proc)
        await proc.wait()


async def run(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    log_path: str | Path | None = None,
    log_label: str = "",
    input: bytes | None = None,
    separate_stderr: bool = False,
    inherit_output: bool = False,
    log_output: bool = True,
    output_to_file: bool = False,
) -> CommandResult:
    """Run a command asynchronously and return a `CommandResult`.

    Parameters
    ----------
    argv:       command + args as a list — never a string (no shell).
    cwd:        working directory for the child process.
    timeout:    seconds before the runner kills the process. `None` = no timeout.
    env:        environment overrides; unset → inherit parent.
    log_path:   if provided, append a formatted log entry after the run.
    log_label:  prefix for the log entry (e.g. "provisioning: anthropic").
    input:      bytes written to the child's stdin (a passphrase, a payload);
                without it stdin is /dev/null so nothing can hang on a prompt.
    separate_stderr:  keep stderr apart (`result.stderr`) instead of merging it
                into `output`. For callers that parse stdout.
    inherit_output:   do not capture at all — the child writes straight to
                this process's stdout/stderr (long setup scripts whose progress
                must be visible live). `output` is then empty.
    log_output: False keeps the output out of every log entry (the command
                and exit status are still logged). For output with credentials.
    output_to_file:   capture into temp files instead of pipes and return as
                soon as the child exits. For commands that launch a daemon: a
                pipe stays open while any descendant holds it, so `communicate()`
                would wait on the daemon rather than the command.
    """
    if not argv:
        raise ValueError("argv must be non-empty")

    argv_list = [str(a) for a in argv]
    ts = datetime.now(timezone.utc).isoformat()
    started = asyncio.get_event_loop().time()

    out_file = tempfile.TemporaryFile() if output_to_file and not inherit_output else None
    err_file = tempfile.TemporaryFile() if out_file is not None and separate_stderr else None
    if inherit_output:
        stdout_target = stderr_target = None
    elif out_file is not None:
        stdout_target, stderr_target = out_file, (err_file if err_file is not None else out_file)
    else:
        stdout_target = asyncio.subprocess.PIPE
        stderr_target = asyncio.subprocess.PIPE if separate_stderr else asyncio.subprocess.STDOUT

    result: CommandResult
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv_list,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
            stdout=stdout_target,
            stderr=stderr_target,
            # own session => own process group, so a timeout can kill the
            # whole tree (see _kill_tree). Trade-off: a child no longer dies
            # with the server on Ctrl+C, so long-running calls pass a timeout.
            start_new_session=(os.name == "posix"),
        )
    except FileNotFoundError:
        result = CommandResult(
            argv=argv_list,
            returncode=-1,
            output=f"{argv_list[0]} not found in PATH",
            duration_seconds=0.0,
            binary_missing=True,
        )
        _emit_logs(ts=ts, label=log_label, argv=argv_list, cwd=cwd, result=result, log_path=log_path,
                   log_output=log_output)
        return result
    except Exception as e:  # noqa: BLE001 — surface as CommandResult, never raise
        result = CommandResult(
            argv=argv_list,
            returncode=-1,
            output=f"[exception] {e}",
            duration_seconds=0.0,
            exception=str(e),
        )
        _emit_logs(ts=ts, label=log_label, argv=argv_list, cwd=cwd, result=result, log_path=log_path,
                   log_output=log_output)
        return result

    try:
        waiter = (proc.communicate(input=input) if out_file is None
                  else _wait_and_read_files(proc, input, out_file, err_file))
        if timeout is not None:
            stdout, stderr = await asyncio.wait_for(waiter, timeout=timeout)
        else:
            stdout, stderr = await waiter
    except asyncio.TimeoutError:
        # Kill the whole tree; _kill_tree swallows the ProcessLookupError that
        # asyncio raises when the child exited in the instant between the
        # timeout firing and the kill (the runner promises never to raise).
        _kill_tree(proc)
        await proc.communicate()
        for f in (out_file, err_file):
            if f is not None:
                f.close()
        result = CommandResult(
            argv=argv_list,
            returncode=proc.returncode if proc.returncode is not None else -1,
            output=f"[timed out after {timeout}s]",
            duration_seconds=asyncio.get_event_loop().time() - started,
            timed_out=True,
        )
        _emit_logs(ts=ts, label=log_label, argv=argv_list, cwd=cwd, result=result, log_path=log_path,
                   log_output=log_output)
        return result
    except BaseException:
        # Cancelled (a request went away, a task was stopped, the server shuts
        # down): the child and everything it started must not outlive the
        # call. SIGTERM first, so a program that cleans up on exit can (git
        # removes its .lock files), SIGKILL after CANCEL_GRACE_S, and reaped
        # before the cancellation travels on, so no zombie is left either.
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(_stop_tree(proc, CANCEL_GRACE_S))
        for f in (out_file, err_file):
            if f is not None:
                f.close()
        raise

    duration = asyncio.get_event_loop().time() - started
    result = CommandResult(
        argv=argv_list,
        returncode=proc.returncode if proc.returncode is not None else -1,
        output=(stdout or b"").decode(errors="replace"),
        duration_seconds=duration,
        stderr=(stderr or b"").decode(errors="replace") if separate_stderr else "",
    )
    _emit_logs(ts=ts, label=log_label, argv=argv_list, cwd=cwd, result=result, log_path=log_path,
               log_output=log_output)
    return result


async def _wait_and_read_files(proc, input: bytes | None, out_file, err_file) -> tuple[bytes, bytes | None]:
    """`communicate()` for output captured in files (`output_to_file`): waits
    for the child alone, then reads back and closes the files."""
    if input is not None:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            proc.stdin.write(input)
            await proc.stdin.drain()
        proc.stdin.close()
    await proc.wait()

    def read_back(f) -> bytes:
        with f:
            f.seek(0)
            return f.read()

    return read_back(out_file), (read_back(err_file) if err_file is not None else None)


async def run_watched(
    argv: Sequence[str],
    *,
    on_stderr: Callable[[bytes], None],
    idle_timeout: float,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    log_label: str = "",
) -> CommandResult:
    """Run a command whose progress comes on stderr (``git clone --progress``),
    stopping it when it goes quiet rather than after a fixed time.

    Stdout goes to /dev/null. Stderr is handed to ``on_stderr`` in chunks as
    it arrives (split it into lines yourself: progress lines end in ``\r``).
    If nothing arrives for ``idle_timeout`` seconds the whole process group is
    stopped and ``timed_out`` is set, so a slow command that keeps reporting
    is never cut off. Cancelling the call stops the group (SIGTERM, SIGKILL
    after `CANCEL_GRACE_S`) and reaps it before the cancellation travels on.
    Output is never logged (it can echo URLs and headers); `output` and
    `stderr` on the result are empty.
    """
    if not argv:
        raise ValueError("argv must be non-empty")
    argv_list = [str(a) for a in argv]
    ts = datetime.now(timezone.utc).isoformat()
    loop = asyncio.get_running_loop()
    started = loop.time()

    def finish(returncode: int, **flags) -> CommandResult:
        result = CommandResult(argv=argv_list, returncode=returncode, output=flags.pop("output", ""),
                               duration_seconds=loop.time() - started, **flags)
        _emit_logs(ts=ts, label=log_label, argv=argv_list, cwd=cwd, result=result, log_path=None, log_output=False)
        return result

    try:
        proc = await asyncio.create_subprocess_exec(
            *argv_list, cwd=str(cwd) if cwd is not None else None, env=env,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE, start_new_session=(os.name == "posix"),
        )
    except FileNotFoundError:
        return finish(-1, output=f"{argv_list[0]} not found in PATH", binary_missing=True)
    except Exception as e:  # noqa: BLE001 — surface as CommandResult, never raise
        return finish(-1, output=f"[exception] {e}", exception=str(e))

    async def stop() -> None:
        # Keep reading stderr meanwhile: a full, unread pipe would hide the
        # EOF asyncio waits for before it reports the exit.
        drain = asyncio.ensure_future(_drain_stream(proc.stderr))
        try:
            await _stop_tree(proc, CANCEL_GRACE_S)
        finally:
            _kill_tree(proc)  # helpers that outlived the leader's SIGTERM
            drain.cancel()

    try:
        while True:
            try:
                chunk = await asyncio.wait_for(proc.stderr.read(1 << 13), idle_timeout)
            except asyncio.TimeoutError:
                await stop()
                return finish(proc.returncode if proc.returncode is not None else -1,
                              output=f"[no output for {idle_timeout}s]", timed_out=True)
            if not chunk:
                break
            on_stderr(chunk)
        try:
            await asyncio.wait_for(proc.wait(), idle_timeout)
        except asyncio.TimeoutError:
            await stop()
            return finish(-1, output=f"[no exit {idle_timeout}s after its output closed]", timed_out=True)
        return finish(proc.returncode)
    except BaseException:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(stop())
        raise


async def _drain_stream(stream: asyncio.StreamReader | None) -> None:
    if stream is None:
        return
    with contextlib.suppress(Exception):
        while await stream.read(1 << 16):
            pass


def run_sync(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    log_path: str | Path | None = None,
    log_label: str = "",
    input: bytes | None = None,
    separate_stderr: bool = False,
    inherit_output: bool = False,
    log_output: bool = True,
) -> CommandResult:
    """Synchronous sibling of `run` — for scripts, startup probes, or tests.
    Same options as `run`.

    Do NOT call this from inside an async handler — it will block the
    event loop. Use `run` there.
    """
    if not argv:
        raise ValueError("argv must be non-empty")

    argv_list = [str(a) for a in argv]
    ts = datetime.now(timezone.utc).isoformat()
    import time
    started = time.monotonic()

    timed_out = False
    try:
        with subprocess.Popen(
            argv_list,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=None if inherit_output else subprocess.PIPE,
            stderr=None if inherit_output else subprocess.PIPE,
            start_new_session=(os.name == "posix"),
        ) as proc:
            try:
                stdout, stderr = proc.communicate(input=input, timeout=timeout)
            except subprocess.TimeoutExpired:
                # Match the async runner: killing just the direct child can
                # leave a scheduled command's helpers running and holding pipes.
                _kill_tree(proc)
                stdout, stderr = proc.communicate()
                timed_out = True
            except BaseException:
                # Interrupted (Ctrl-C, or a script's own SIGTERM handler, as
                # the Launchpad deploy's Stop): as the async runner does,
                # SIGTERM first so a program that cleans up on exit can (git
                # removes its .lock files; a SIGKILLed git leaves
                # .git/index.lock and every later git command fails), SIGKILL
                # after CANCEL_GRACE_S, reaped before the exception travels on.
                _stop_tree_sync(proc, CANCEL_GRACE_S)
                raise
            completed = subprocess.CompletedProcess(argv_list, proc.returncode, stdout, stderr)
    except FileNotFoundError:
        result = CommandResult(
            argv=argv_list,
            returncode=-1,
            output=f"{argv_list[0]} not found in PATH",
            duration_seconds=0.0,
            binary_missing=True,
        )
        _emit_logs(ts=ts, label=log_label, argv=argv_list, cwd=cwd, result=result, log_path=log_path,
                   log_output=log_output)
        return result
    except Exception as e:  # noqa: BLE001
        result = CommandResult(
            argv=argv_list,
            returncode=-1,
            output=f"[exception] {e}",
            duration_seconds=time.monotonic() - started,
            exception=str(e),
        )
        _emit_logs(ts=ts, label=log_label, argv=argv_list, cwd=cwd, result=result, log_path=log_path,
                   log_output=log_output)
        return result

    out = _text(completed.stdout)
    err = _text(completed.stderr)
    result = CommandResult(
        argv=argv_list,
        returncode=completed.returncode,
        output=(out if separate_stderr else out + err) + (f"[timed out after {timeout}s]" if timed_out else ""),
        duration_seconds=time.monotonic() - started,
        timed_out=timed_out,
        stderr=err if separate_stderr else "",
    )
    _emit_logs(ts=ts, label=log_label, argv=argv_list, cwd=cwd, result=result, log_path=log_path,
               log_output=log_output)
    return result


async def run_chain(
    argvs: Sequence[Sequence[str]],
    *,
    cwd: str | Path | None = None,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    log_path: str | Path | None = None,
    log_label: str = "",
    abort_on_failure: bool = True,
) -> list[CommandResult]:
    """Run a sequence of commands, optionally aborting on the first failure.

    Matches the provider/channel provisioning pattern — batch first, then
    post-commands — so those call sites can migrate to this helper later
    without reshaping their control flow.
    """
    results: list[CommandResult] = []
    for argv in argvs:
        result = await run(
            argv,
            cwd=cwd,
            timeout=timeout,
            env=env,
            log_path=log_path,
            log_label=log_label,
        )
        results.append(result)
        if not result.ok and abort_on_failure:
            if log_path is not None:
                _write_log(
                    Path(log_path),
                    f"[chain aborted{' for ' + log_label if log_label else ''} at: {' '.join(argv)}]\n",
                )
            break
    return results
