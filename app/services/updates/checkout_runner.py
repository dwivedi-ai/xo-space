"""Update a normal install: Space's own git checkout, its packages and the UI
build it names, then restart Space the way it was started. ``app.services.updates``
starts it in its own session, so it outlives the server it restarts:

    python -m app.services.updates.checkout_runner <run dir> --branch main --restart native ...

``runner.sh`` beside it is the hosted image's. Both keep the same run folder
(``state.json``, ``log``) and the same lock, so one runs at a time; a second
one exits 3 and leaves no folder. A failure before the checkout moves changes
nothing, and one after it (packages, UI) goes back to the previous commit.

Everything this module needs is imported at the top: once the checkout has
moved, an import would load the new version's code.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import sys
import time
import traceback
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from app.services.updates import checkout, interface_due
from app.core.errors import ServiceError
from app.core.commands import CommandResult, process_start_ticks, run_sync

_PACKAGES_TIMEOUT_S = 900
_INTERFACE_TIMEOUT_S = 600
_RESTART_TIMEOUT_S = 120
_STOP_TIMEOUT_S = 60
_HEALTH_TIMEOUT_S = 120
_POLL_S = 0.5
_COLOR = re.compile(r"\x1b\[[0-9;]*m")
_UPDATED = "Updated"
FOREGROUND = "Updated. Stop Space with Ctrl-C and start it again to use the new version."


class Failed(Exception):
    """The update stopped; the message is what the person reads."""


class Runner:
    def __init__(self, options: argparse.Namespace) -> None:
        self.options, self.root, self.run_dir = options, options.root.resolve(), options.run_dir.resolve()
        self.log_path = self.run_dir / "log"
        self.server_ticks = process_start_ticks(options.server_pid) if options.server_pid else None

    # --- progress ----------------------------------------------------------------

    def log(self, text: str) -> None:
        with self.log_path.open("a", encoding="utf-8") as out:
            out.write(f"{datetime.now(timezone.utc):%H:%M:%S} {text}\n")

    def state(self, phase: str, message: str, **extra: float) -> None:
        self.log(f"[{phase}] {message}")
        body = {"phase": phase, "message": message, "at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}", **extra}
        temporary = self.run_dir / "state.tmp"
        temporary.write_text(json.dumps(body), encoding="utf-8")
        os.replace(temporary, self.run_dir / "state.json")

    def command(self, argv: list[str], timeout: float) -> CommandResult:
        return run_sync(argv, cwd=self.root, timeout=timeout, log_path=self.log_path, separate_stderr=True)

    # --- the steps ---------------------------------------------------------------

    def update(self) -> str:
        """Do it; the message to finish with. Raises :class:`Failed`."""
        self.state("prepare", f"Downloading {self.options.branch}")
        try:
            plan = checkout.plan(self.root, self.options.branch)
            checkout.refuse_unsafe(self.root, plan)
        except ServiceError as exc:
            raise Failed(f"{exc.message} Nothing was changed.") from exc
        again = self.options.reinstall
        interface = again or bool(plan.changed) or interface_due()
        if not plan.changed and not interface:
            return "Already up to date"
        install = self.package_command() if again or "requirements.txt" in plan.changed else None
        if plan.changed:
            self.state("backend", f"Updating Space to {plan.latest[:8]}")
            try:
                checkout.move(self.root, plan)
            except ServiceError as exc:
                raise Failed(f"{exc.message} Nothing was changed.") from exc
        try:
            if install:
                self.state("backend", "Installing Space's packages")
                self.step("install Space's packages", install, _PACKAGES_TIMEOUT_S)
            self.state("frontend", "Installing the UI")
            self.install_interface()
        except Exception as exc:
            reason = str(exc) if isinstance(exc, Failed) else f"The update hit an unexpected error ({exc!r})."
            self.log(reason)
            raise Failed(f"{reason} {self.go_back(plan, install)}") from exc
        # The UI's files are read as they are asked for; only new Space code or packages need a restart.
        return self.restart() if plan.changed or install else _UPDATED

    def step(self, what: str, argv: list[str], timeout: float) -> None:
        result = self.command(argv, timeout)
        if not result.ok:
            raise Failed(f"Couldn't {what}: {checkout.why(result)}.")

    def python(self) -> str:
        """The checkout's own interpreter, as cowork-api.sh picks it."""
        own = self.root / "venv" / "bin" / "python"
        return str(own) if os.access(own, os.X_OK) else sys.executable

    def package_command(self) -> list[str]:
        """How this install takes packages: pip, or uv for the environment
        install.sh makes, which has no pip."""
        python = self.python()
        if self.command([python, "-m", "pip", "--version"], 60).ok:
            return [python, "-m", "pip", "install", "--no-input", "--disable-pip-version-check",
                    "-r", "requirements.txt"]
        uv = shutil.which("uv") or shutil.which(str(Path.home() / ".local" / "bin" / "uv"))
        if uv:
            return [uv, "pip", "install", "--python", python, "-r", "requirements.txt"]
        raise Failed(f"The update needs pip or uv to install packages, and {python} has neither. "
                     "Install uv, then update again. Nothing was changed.")

    def install_interface(self) -> None:
        if not (self.root / "app" / "services" / "ui_build" / "__main__.py").is_file():
            self.log("this version of Space names no UI build; nothing to install")
            return
        self.step("install the UI", [self.python(), "-m", "app.services.ui_build", "install"], _INTERFACE_TIMEOUT_S)

    def go_back(self, plan: checkout.Plan, install: list[str] | None) -> str:
        """Undo the move; the sentence that says where that leaves Space."""
        if plan.changed:
            try:
                checkout.move_back(self.root, plan)
            except ServiceError as exc:
                return (f"Going back failed too: {exc.message} Space keeps running the previous version until it "
                        f"stops; run `git reset --keep {plan.head[:12]}` in {self.root}, then ./install.sh.")
        if install and plan.changed and not self.command(install, _PACKAGES_TIMEOUT_S).ok:
            return ("Space went back to the previous version, but its packages may be partly updated. "
                    f"Run ./install.sh in {self.root} before restarting Space.")
        return "Space went back to the previous version." if plan.changed else "Space's version didn't change."

    # --- restart -----------------------------------------------------------------

    def restart(self) -> str:
        mode, pid = self.options.restart, self.options.server_pid
        if mode == "foreground":
            return FOREGROUND
        # The restart stops the server's child processes, and this is one. A handler, not SIG_IGN:
        # an ignored signal would stay ignored in the server started below.
        signal.signal(signal.SIGTERM, lambda *_: None)
        self.state("backend", "Restarting Space", restarting_at=time.time())
        if mode == "native":
            done = self.command(["./cowork-api.sh", "restart-owned", str(self.options.native_pid), str(pid)],
                                _RESTART_TIMEOUT_S)
            if not done.ok:
                output = _COLOR.sub("", done.output.strip() or done.stderr).strip().splitlines()
                raise Failed("The new version is installed, but Space couldn't restart "
                             f"({'it took too long' if done.timed_out else output[-1] if output else 'no output'}). "
                             f"Run ./cowork-api.sh restart in {self.root}.")
        else:
            if not self.stopped():
                os.kill(pid, signal.SIGTERM)
            if not self.wait(self.stopped, _STOP_TIMEOUT_S):
                raise Failed("The new version is installed, but the running Space didn't stop. Restart it to use it.")
        if not self.wait(self.healthy, _HEALTH_TIMEOUT_S):
            raise Failed(f"The new version is installed, but Space didn't answer at {self.options.health} after the "
                         "restart. Its log says why.")
        return _UPDATED

    def stopped(self) -> bool:
        pid = self.options.server_pid
        if self.server_ticks is not None:
            return process_start_ticks(pid) != self.server_ticks
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def healthy(self) -> bool:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(self.options.health, timeout=3) as answer:
                return answer.status == 200
        except OSError:
            return False

    @staticmethod
    def wait(ready, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while not ready():
            if time.monotonic() >= deadline:
                return False
            time.sleep(_POLL_S)
        return True


def _options(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="checkout_runner")
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--restart", choices=("native", "managed", "foreground"), required=True)
    parser.add_argument("--server-pid", type=int, default=0)
    parser.add_argument("--native-pid", type=int, default=0)
    parser.add_argument("--health", default="http://127.0.0.1:5002/health")
    parser.add_argument("--reinstall", action="store_true")
    options = parser.parse_args(argv)
    if (options.restart != "foreground" and options.server_pid <= 1) or (
            options.restart == "native" and options.native_pid <= 1):
        parser.error("this restart needs the server's process ids")
    return options


def main(argv: list[str]) -> int:
    options = _options(argv)
    runs = options.run_dir.parent
    runs.mkdir(parents=True, exist_ok=True)
    # Held until this process ends; Python never passes the descriptor to a child.
    lock = os.open(runs / "lock", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock)
        print("another update is already running", file=sys.stderr)
        return 3
    try:
        options.run_dir.mkdir(exist_ok=True)
        runner = Runner(options)
        try:
            message = runner.update()
        except Failed as exc:
            runner.state("failed", str(exc))
            return 1
        except Exception as exc:
            runner.log(traceback.format_exc())
            runner.state("failed", f"The update hit an unexpected error ({type(exc).__name__}). "
                                   f"The details are in {runner.log_path}.")
            return 1
        runner.state("ok", message)
        return 0
    finally:
        os.close(lock)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
