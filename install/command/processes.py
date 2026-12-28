"""Which processes are ours. A process is only ever stopped after this says it is."""

from __future__ import annotations

import contextlib
import fcntl
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Callable, Iterator

from command.places import Problem


def started(pid: int) -> str | None:
    """When ``pid`` started, as an opaque mark; None when there is no such process.

    A process id alone proves nothing: the system gives it to another program later. Id and start together do."""
    if pid <= 1:
        return None
    stat = Path(f"/proc/{pid}/stat")
    if Path("/proc/self/stat").exists():
        try:
            fields = stat.read_text(errors="replace").rpartition(")")[2].split()
        except OSError:
            return None
        return None if fields[0] == "Z" else fields[19]
    found = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True,
                           env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    state, _, when = found.stdout.strip().partition(" ")
    return None if found.returncode != 0 or not when or state.startswith("Z") else when.strip()


def is_same(pid: object, mark: object) -> bool:
    return isinstance(pid, int) and bool(mark) and started(pid) == mark


def wait_for(check: Callable[[], bool], seconds: float, every: float = 0.1) -> bool:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() >= deadline:
            return False
        time.sleep(every)
    return True


def stop(pid: object, mark: object, seconds: float) -> bool:
    """Ask the process to end, and end it when it hasn't after ``seconds``. Only if it is still the same one."""
    if not is_same(pid, mark):
        return True
    for kind, patience in ((signal.SIGTERM, seconds), (signal.SIGKILL, 5.0)):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, kind)
        if wait_for(lambda: not is_same(pid, mark), patience):
            return True
    return False


def commands() -> list[str]:
    """The command line of every process of this user."""
    found = subprocess.run(["ps", "-U", str(os.getuid()), "-o", "args="], capture_output=True, text=True,
                           errors="replace") if _has("ps") else None
    if found is not None and found.returncode == 0:
        return [line.strip() for line in found.stdout.splitlines() if line.strip()]
    lines = []
    for folder in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            if folder.stat().st_uid == os.getuid():
                lines.append((folder / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip())
    return [line for line in lines if line]


def _has(program: str) -> bool:
    import shutil
    return shutil.which(program) is not None


# ── locks ────────────────────────────────────────────────────────────────────

class Lock:
    """A file lock. The system drops it when its holder ends, however it ends, so it is never left behind."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def take(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        # is_held() has the lock for an instant when it looks, which is not the same as somebody holding it.
        if not wait_for(lambda: _locked(fd), 1.0, 0.05):
            os.close(fd)
            return False
        self._fd = fd
        return True

    def drop(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def _locked(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def is_held(path: Path) -> bool:
    """Whether some process holds the lock at ``path`` now."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return not _locked(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def only_one(path: Path) -> Iterator[None]:
    """One command that changes something at a time."""
    lock = Lock(path)
    if not lock.take():
        raise Problem("Another xo-space command is changing this install right now. Try again when it is done.")
    try:
        yield
    finally:
        lock.drop()
