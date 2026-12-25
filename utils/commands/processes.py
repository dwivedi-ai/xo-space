"""The processes that are running: which ones XO started, who their parent is, and how to stop one safely."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from pathlib import Path
from typing import Callable


def _stat_fields(pid: int) -> list[str] | None:
    """``/proc/<pid>/stat`` from field 3 (state) on, or None when it can't be
    read. The command name (field 2) is in parentheses and may itself hold
    spaces or ')', so fields are counted from the last ')'."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return stat[stat.rfind(")") + 2:].split()


def _stat_int(fields: list[str] | None, field: int) -> int | None:
    """Field number `field` (1-based, as in proc(5)) of `_stat_fields`."""
    try:
        return int(fields[field - 3]) if fields else None
    except (IndexError, ValueError):
        return None


def process_start_ticks(pid: int) -> int | None:
    """The process's start time in clock ticks since boot (``/proc/<pid>/stat``
    field 22), or None where it can't be read (gone, or no procfs). Together
    with the pid it names one process for good within one boot: a recycled pid
    has a later start time."""
    return _stat_int(_stat_fields(pid), 22)


def process_parent(pid: int) -> int | None:
    """The process's parent pid (``/proc/<pid>/stat`` field 4), or None where
    it can't be read."""
    return _stat_int(_stat_fields(pid), 4)


def boot_time() -> float | None:
    """When this machine booted (epoch seconds, ``btime`` in /proc/stat), or
    None without procfs. Start ticks only name a process within one boot, so a
    registry row from before this time names nothing that is still running."""
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


async def reap_orphan(pid: int, start_ticks: int | None, *, belongs: Callable[[int], bool],
                      grace_s: float = 5.0) -> bool:
    """Stop a process an earlier run of this server started and lost track of,
    and everything left in its session.

    `spawn_stream` starts each child as a session leader, so its session id is
    its pid, and Linux doesn't hand that number out again while any process
    still names it as its session. So the members of session `pid` are the
    recorded process's own helpers, even after the process itself has gone (a
    CLI that quit on stdin EOF while its MCP servers live on). Only processes
    started no earlier than `start_ticks` are touched, each one checked again
    once a pidfd names it. They get SIGTERM, then SIGKILL after `grace_s`.

    A pid and a start time say which process a row names, not whose it is: a
    copy of the registry names the processes of the server it was copied
    from, running on the same machine. So every member about to be signalled
    (the recorded process too, while it runs) must satisfy `belongs`, the
    caller's proof that it is the caller's own work, checked once its pidfd
    names it. If any one fails, nothing is signalled.

    `start_ticks` only names a process within one boot: the caller passes rows
    from this boot only (`boot_time`). Returns True when the recorded process
    and its session are gone afterwards, whether stopped here or gone already;
    False when something survived, when a member isn't proven the caller's,
    or when it can't be told (no start time recorded, no procfs).
    """
    if start_ticks is None:
        return False
    now = process_start_ticks(pid)
    if now is not None and now != start_ticks:
        return True     # the pid was freed and reused, so the session had emptied first
    members = await asyncio.to_thread(_session_members, pid, start_ticks)
    if members is None:
        return False
    pidfds = _open_members(members, pid, start_ticks, belongs)
    if pidfds is None:
        return False
    try:
        alive = await signal_and_wait(pidfds, signal.SIGTERM, grace_s)
        alive = await signal_and_wait(alive, signal.SIGKILL, grace_s)
    finally:
        for fd in pidfds:
            os.close(fd)
    if alive:
        return False
    # A member may have started another while it was being stopped.
    return await asyncio.to_thread(_session_members, pid, start_ticks) == []


def _session_members(sid: int, start_ticks: int) -> list[int] | None:
    """The processes of session `sid` started no earlier than `start_ticks`,
    or None when /proc can't be read. Empty when `sid` now leads a session
    that isn't the recorded one: the number was reused, so ours had ended."""
    try:
        entries = [int(e.name) for e in os.scandir("/proc") if e.name.isdigit()]
    except OSError:
        return None
    members = []
    for pid in entries:
        fields = _stat_fields(pid)
        if _stat_int(fields, 6) != sid or fields[0] == "Z":   # a zombie has exited already
            continue
        ticks = _stat_int(fields, 22)
        if pid == sid and ticks != start_ticks:
            return []
        if ticks is not None and ticks >= start_ticks:
            members.append(pid)
    return members


def _open_members(pids: list[int], sid: int, start_ticks: int, belongs: Callable[[int], bool]) -> list[int] | None:
    """A pidfd for each process that is still running in session `sid` once
    the fd names it. From then on a signal sent through the fd can't reach a
    process that took over a freed pid. None, with every fd closed, when one
    of them fails `belongs`."""
    pidfds = []
    for pid in pids:
        try:
            fd = os.pidfd_open(pid)
        except OSError:
            continue        # gone already
        fields = _stat_fields(pid)
        ticks = _stat_int(fields, 22)
        if _stat_int(fields, 6) != sid or ticks is None or ticks < start_ticks or fields[0] == "Z":
            os.close(fd)    # exited, or the pid was reused
            continue
        pidfds.append(fd)
        if not belongs(pid):
            for opened in pidfds:
                os.close(opened)
            return None
    return pidfds


async def signal_and_wait(pidfds: list[int], sig: int, timeout: float) -> list[int]:
    """Send `sig` through each pidfd; return the ones still running after
    `timeout`. A process this user may not signal (one started under sudo)
    simply stays running: it is reported, never an error."""
    for fd in pidfds:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            signal.pidfd_send_signal(fd, sig)
    exited = await asyncio.gather(*(_pidfd_exited(fd, timeout) for fd in pidfds))
    return [fd for fd, done in zip(pidfds, exited) if not done]


async def _pidfd_exited(pidfd: int, timeout: float) -> bool:
    """Wait until the pidfd becomes readable (the process exited)."""
    loop = asyncio.get_running_loop()
    exited = loop.create_future()
    loop.add_reader(pidfd, lambda: exited.done() or exited.set_result(True))
    try:
        return await asyncio.wait_for(exited, timeout=timeout)
    except asyncio.TimeoutError:
        return False
    finally:
        loop.remove_reader(pidfd)
