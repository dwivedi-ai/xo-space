"""``xo-space run``: the one thing that keeps Space running.

systemd, launchd, a container and the plain background process all start this. It takes the lock on the state folder,
starts the server, starts it again when it ends by itself, and stops only the process it started.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from command import health, processes, settings
from command.places import Places, Problem, version_of, write_json

#: Seconds to wait before each further start of a server that keeps ending.
PAUSES = (0, 1, 2, 5, 10, 30, 60)
#: A server that ran this long was fine: the count of failed starts begins again.
STEADY_SECONDS = 60.0
STOP_SECONDS = 20.0
LOG_BYTES = 20 * 1024 * 1024


class AlreadyRuns(Problem):
    """Somebody else has this state folder."""


class Supervisor:
    def __init__(self, places: Places, *, foreground: bool) -> None:
        self.places = places
        self.foreground = foreground
        self.lock = processes.Lock(places.running_lock)
        self.server: subprocess.Popen | None = None
        self.server_mark: str | None = None
        self.stopping = threading.Event()
        self.exits = 0
        self.was_healthy = False
        self.ended = ""
        self.again = False

    def run(self) -> int:
        if not self.lock.take():
            raise AlreadyRuns("XO Space already runs on this state folder "
                          f"({self.places.state}). See it with: xo-space status")
        try:
            self.places.keep_private()
            self._stop_leftover()
            refuse_older(self.places)
            if self._resume_update():
                self.again = True                               # cli.py starts the version that is current now
                return 0
            for kind in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(kind, lambda *_: self.stopping.set())
            return self._keep_running()
        finally:
            self._stop_server()
            with contextlib.suppress(OSError):
                self.places.live.unlink()
            self.lock.drop()

    # ── one server after another ─────────────────────────────────────────
    def _keep_running(self) -> int:
        self.places.stop_requested.unlink(missing_ok=True)
        while not self.stopping.is_set():
            begun = time.monotonic()
            self.was_healthy = False
            self._start_server()
            self._watch()
            if self.stopping.is_set():
                break
            if self.places.stop_requested.exists():             # stopped from the web page
                self.say("Stopped from Space's own page.")
                self.places.stop_requested.unlink(missing_ok=True)
                break
            steady = self.was_healthy and time.monotonic() - begun >= STEADY_SECONDS
            self.exits = 1 if steady or self.was_healthy else self.exits + 1
            pause = PAUSES[min(self.exits - 1, len(PAUSES) - 1)]
            self.say(f"The server ended ({self.ended}). Starting it again{f' in {pause} s' if pause else ''}.")
            self._write("waiting")
            if self.exits >= health.TRIES and self._undo_update():
                self.again = True                               # cli.py starts the version that is current now
                return 0
            self.stopping.wait(pause)
        return 0

    def _start_server(self) -> None:
        host, port, exact = settings.wanted(self.places)
        self.root = self.places.root()
        self.version = version_of(self.root)
        chosen = settings.pick_port(host, port, exact)
        if chosen != port:
            self.say(f"Port {port} is in use by another program, so Space uses {chosen}.")
        self.url = settings.local_url(host, chosen)
        env = settings.server_env(self.places, self.version, host, chosen)
        Path(env["XO_PROJECTS_ROOT"]).mkdir(parents=True, exist_ok=True)
        command = [str(self.root / "python" / "bin" / "python3"), "-u", "-E", "-s", "-B",
                   str(self.root / "app" / "install" / "run_space.py")]
        self.places.log.parent.mkdir(parents=True, exist_ok=True)
        rotate(self.places.log)
        self.say(f"Starting XO Space {self.version or ''} at {self.url}")
        with open(self.places.log, "ab") as log:
            # A session of its own: Ctrl-C in this terminal then reaches only this process, which stops the server.
            self.server = subprocess.Popen(command, cwd=self.root / "app", env=env, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE if self.foreground else log,
                                           stderr=subprocess.STDOUT, start_new_session=True)
        self.server_mark = processes.started(self.server.pid)
        if self.foreground:
            threading.Thread(target=self._show, args=(self.server.stdout,), daemon=True).start()
        self._write("starting")

    def _show(self, stream) -> None:
        """The server's output, on this terminal and in the log."""
        with open(self.places.log, "ab", buffering=0) as log:
            for line in iter(stream.readline, b""):
                log.write(line)
                with contextlib.suppress(OSError, ValueError):
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()

    def _watch(self) -> None:
        """Until the server ends or this is asked to stop."""
        checked = looked = 0.0
        while not self.stopping.is_set():
            code = self.server.poll()
            if code is not None:
                self.ended = f"signal {-code}" if code < 0 else f"exit code {code}"
                return
            now = time.monotonic()
            if not self.was_healthy and now - checked > 0.5:
                checked = now
                if health.answers(self.url, self.server.pid):
                    self.was_healthy = True
                    self._write("running")
                    self._update_worked()
            if now - looked > 60:
                looked = now
                rotate(self.places.log)
            self.stopping.wait(0.2 if not self.was_healthy else 0.5)

    def _stop_server(self) -> None:
        if self.server is None or self.server.poll() is not None:
            return
        self._write("stopping")
        self.server.terminate()
        try:
            self.server.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            self.say(f"The server was still busy after {STOP_SECONDS:.0f} seconds, so it was ended.")
            self.server.kill()
            self.server.wait()

    def _stop_leftover(self) -> None:
        """A server whose supervisor was killed still has the port and the database. It is ours: end it first."""
        if left := health.leftover(self.places):
            self.say("Ending the server that an earlier run left behind.")
            processes.stop(left["server_pid"], left["server_mark"], STOP_SECONDS)

    # ── an update that was cut off (the machine went down while it waited) ───
    def _update_worked(self) -> None:
        from command import update
        update.finish_alone(self.places, self.version)

    def _resume_update(self) -> bool:
        """Whether that changed the version in use."""
        from command import update
        before = self.places.version()
        if not processes.is_held(self.places.command_lock):
            update.resume(self.places)
        return self.places.version() != before

    def _undo_update(self) -> bool:
        from command import update
        return update.undo_alone(self.places, self.say)

    # ── saying what goes on ──────────────────────────────────────────────
    def _write(self, phase: str) -> None:
        with contextlib.suppress(OSError):          # a full disk must not end Space
            write_json(self.places.live, {
                "pid": os.getpid(), "mark": processes.started(os.getpid()), "phase": phase, "version": self.version,
                "url": self.url, "server_pid": self.server.pid, "server_mark": self.server_mark, "exits": self.exits,
                "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "foreground": self.foreground})

    def say(self, text: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} xo-space: {text}\n"
        self.places.log.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError), open(self.places.log, "a", encoding="utf-8") as log:
            log.write(line)
        if self.foreground:
            print(line, end="", flush=True)


def refuse_older(places: Places) -> None:
    """A Space that was started another way (the older installer, a container) has this state folder: leave it alone."""
    if not processes.is_held(places.engine_lock) or health.leftover(places):
        return
    try:
        pid = places.engine_lock.read_text(encoding="utf-8").strip()
    except OSError:
        pid = ""
    raise AlreadyRuns(f"Another XO Space{f' (process {pid})' if pid.isdigit() else ''} already runs on {places.state}, and "
                  "xo-space didn't start it. Stop it the way it was started (Ctrl-C in its terminal, or "
                  "./cowork-api.sh stop in its folder), then run: xo-space start")


def rotate(log: Path) -> None:
    """Keep the log at a size a person can open: its older part moves to xo-space.log.1. Cut in place, because the
    server has the file open; it only ever appends."""
    try:
        if log.stat().st_size <= LOG_BYTES:
            return
        older = log.with_name(log.name + ".1")
        with open(log, "rb") as source, open(older, "wb") as target:
            while block := source.read(1024 * 1024):
                target.write(block)
        os.truncate(log, 0)
    except OSError:
        pass


def tail(log: Path, count: int) -> list[str]:
    try:
        with open(log, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 512 * 1024))
            return stream.read().decode("utf-8", errors="replace").splitlines()[-count:]
    except OSError:
        return []
