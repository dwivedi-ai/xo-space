"""How Space runs in the background: systemd on Linux and WSL, launchd on macOS, a plain process elsewhere."""

from __future__ import annotations

import contextlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

from command import health, processes, settings
from command.places import Places, Problem, read_json, write_text

STOP_SECONDS = 45.0
#: Where the program keeps what it knows of each agent.
AGENTS = "config/agents"


def _run(*argv: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


class Plain:
    """A background process of its own. It lives until the machine restarts; nothing starts it at login."""

    kind = "plain"
    says = "a background process"
    at_login = False

    def __init__(self, places: Places, why: str = "") -> None:
        self.places = places
        self.why = why

    def start(self, at_login: bool) -> None:
        self.places.log.parent.mkdir(parents=True, exist_ok=True)
        with open(self.places.log, "ab") as log:
            self.process = subprocess.Popen(
                [str(self.places.launcher()), "run", "--service"], cwd="/", stdin=subprocess.DEVNULL, stdout=log,
                stderr=log, start_new_session=True, env={**os.environ, "QUIRQ_STATE_ROOT": str(self.places.state)})

    def still_there(self) -> bool:
        return self.process.poll() is None

    def stop(self) -> None:
        pass                                    # stop() below ends the process itself

    def remove(self) -> None:
        pass

    def installed(self) -> bool:
        return False


class Service:
    @staticmethod
    def still_there() -> bool:
        return True                             # the service manager starts it again


class Systemd(Service):
    kind = "systemd"
    says = "a systemd user service"
    at_login = True
    why = ""

    def __init__(self, places: Places) -> None:
        self.places = places
        self.unit = f"{places.name}.service"

    @property
    def file(self) -> Path:
        config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        return Path(config) / "systemd" / "user" / self.unit

    @staticmethod
    def works() -> bool:
        if not shutil.which("systemctl"):
            return False
        usual = f"/run/user/{os.getuid()}"
        if not os.environ.get("XDG_RUNTIME_DIR") and os.path.isdir(usual):
            os.environ["XDG_RUNTIME_DIR"] = usual           # missing after `su`, and in some ssh sessions
        return _run("systemctl", "--user", "show-environment").returncode == 0

    def text(self) -> str:
        launcher = str(self.places.launcher()).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        launcher = launcher.replace("$", "$$")
        # KillMode=process: a stop reaches xo-space, which stops the server it started. Whatever else runs under
        # Space, an agent's own gateway or the update that asked for this restart, goes on.
        return ("[Unit]\nDescription=XO Space\n\n"
                f'[Service]\nExecStart="{launcher}" run --service\nRestart=on-failure\nRestartSec=5\n'
                f"KillMode=process\nTimeoutStopSec={STOP_SECONDS:.0f}\n\n"
                "[Install]\nWantedBy=default.target\n")

    def start(self, at_login: bool) -> None:
        self._write()
        self.set_at_login(at_login)
        self._stay_after_logout()
        _run("systemctl", "--user", "reset-failed", self.unit)
        done = _run("systemctl", "--user", "start", self.unit)
        if done.returncode != 0:
            raise Problem(f"systemd couldn't start {self.unit}: {(done.stderr or done.stdout).strip()}")

    def _write(self) -> None:
        text = self.text()
        if not self.file.exists() or self.file.read_text(encoding="utf-8") != text:
            write_text(self.file, text, 0o644)
        _run("systemctl", "--user", "daemon-reload")

    def set_at_login(self, on: bool) -> None:
        self._write()
        done = _run("systemctl", "--user", "enable" if on else "disable", self.unit)
        if done.returncode != 0:
            raise Problem(f"systemd couldn't change {self.unit}: {done.stderr.strip()}")

    def _stay_after_logout(self) -> None:
        """Without lingering, systemd ends a person's services when their last session closes (an ssh window)."""
        user = str(os.getuid())
        if _run("loginctl", "show-user", user, "-p", "Linger").stdout.strip() == "Linger=yes":
            return
        if _run("loginctl", "enable-linger").returncode == 0:
            settings.change(self.places, linger_by_us=True, stops_at_logout=False)
        else:
            settings.change(self.places, stops_at_logout=True)

    def stop(self) -> None:
        if self.installed():
            _run("systemctl", "--user", "stop", self.unit)

    def remove(self) -> None:
        if self.installed():
            _run("systemctl", "--user", "disable", "--now", self.unit)
            self.file.unlink(missing_ok=True)
            _run("systemctl", "--user", "daemon-reload")
        if settings.load(self.places).get("linger_by_us"):
            _run("loginctl", "disable-linger")

    def installed(self) -> bool:
        return self.file.exists()

    def enabled(self) -> bool:
        return _run("systemctl", "--user", "is-enabled", self.unit).stdout.strip() == "enabled"


class Launchd(Service):
    kind = "launchd"
    says = "a launchd agent"
    at_login = True
    why = ""

    def __init__(self, places: Places) -> None:
        self.places = places
        self.label = places.name

    @property
    def login_file(self) -> Path:
        """launchd starts everything in this folder at login."""
        return Path.home() / "Library" / "LaunchAgents" / f"{self.label}.plist"

    @property
    def other_file(self) -> Path:
        """Used when Space shouldn't start at login: launchd doesn't look here by itself."""
        return self.places.own / f"{self.label}.plist"

    @staticmethod
    def works() -> bool:
        return bool(shutil.which("launchctl")) and Launchd._domain() is not None

    @staticmethod
    def _domain() -> str | None:
        """The signed-in desktop session, else the person's background session (ssh)."""
        for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
            if _run("launchctl", "print", domain).returncode == 0:
                return domain
        return None

    def text(self) -> str:
        return plistlib.dumps({
            "Label": self.label, "ProgramArguments": [str(self.places.launcher()), "run", "--service"],
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 5,
            "ExitTimeOut": int(STOP_SECONDS), "AbandonProcessGroup": True,      # as KillMode=process above
            "StandardOutPath": str(self.places.log), "StandardErrorPath": str(self.places.log),
        }).decode()

    def _loaded(self) -> str | None:
        for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
            if _run("launchctl", "print", f"{domain}/{self.label}").returncode == 0:
                return domain
        return None

    def start(self, at_login: bool) -> None:
        self.set_at_login(at_login)
        self.places.log.parent.mkdir(parents=True, exist_ok=True)
        domain = self._domain()
        self.stop()                                     # loaded but not running: it would refuse a second load
        _run("launchctl", "enable", f"{domain}/{self.label}")
        file = self.login_file if at_login else self.other_file
        for _ in range(20):                             # for a moment after a stop, launchd refuses a new start
            done = _run("launchctl", "bootstrap", str(domain), str(file))
            if done.returncode == 0 or self._loaded():
                return
            time.sleep(0.5)
        raise Problem(f"launchd couldn't start {self.label}: {(done.stderr or done.stdout).strip()}")

    def set_at_login(self, on: bool) -> None:
        new, old = (self.login_file, self.other_file) if on else (self.other_file, self.login_file)
        write_text(new, self.text(), 0o644)
        old.unlink(missing_ok=True)

    def stop(self) -> None:
        # Installed over ssh and signed in at the desktop later, it can be in both.
        while (domain := self._loaded()) is not None:
            _run("launchctl", "bootout", f"{domain}/{self.label}")
            if not processes.wait_for(lambda: self._loaded() != domain, STOP_SECONDS):
                return

    def remove(self) -> None:
        self.stop()
        self.login_file.unlink(missing_ok=True)
        self.other_file.unlink(missing_ok=True)

    def installed(self) -> bool:
        return self.login_file.exists() or self.other_file.exists()

    def enabled(self) -> bool:
        return self.login_file.exists()


def gateway(places: Places) -> str | None:
    """The agent with a gateway of its own that lives under Space here, or None.

    Restarting a service would end that gateway, and a bot with it, so Space then stays a plain process. This goes
    when the gateways have services of their own."""
    own_gateway = {}
    for file in sorted((places.root() / "app" / AGENTS).glob("*/manifest.json")):
        with contextlib.suppress(OSError, ValueError):
            manifest = json.loads(file.read_text(encoding="utf-8"))
            if manifest.get("binary") and manifest.get("boot_rank") is None:
                own_gateway[manifest["name"]] = manifest["binary"]
    env = {**settings.read_env(places.env_file), **settings.read_env(places.state / "settings" / "runtime.env")}
    for name in (env.get("AGENT_NAME") or os.environ.get("AGENT_NAME"), env.get("DEFAULT_AGENT")):
        if name in own_gateway:
            return name
    running = processes.commands() if own_gateway else []
    for name, binary in own_gateway.items():
        for line in running:
            words = line.split()
            if any(Path(word).name.startswith(binary) for word in words[:3]) and any("gateway" in w for w in words):
                return name
    return None


def _serves(places: Places) -> bool:
    """The one service of an install is for the state folder the install was made with, not for another one that
    QUIRQ_STATE_ROOT names now."""
    return read_json(places.pointer).get("state") == str(places.state)


def choose(places: Places) -> Plain | Systemd | Launchd:
    if not _serves(places):
        return Plain(places, f"{places.state} isn't the state folder this install was made with")
    if not settings.load(places)["service"]:
        return Plain(places, "you turned the background service off")
    system = Launchd if sys.platform == "darwin" else Systemd
    if not system.works():
        return Plain(places, "this machine has no service manager that xo-space can use")
    if (name := gateway(places)) is not None:
        return Plain(places, f"{name}'s own gateway runs under Space here, and restarting a service would end it")
    return system(places)


def every(places: Places) -> list[Plain | Systemd | Launchd]:
    """Each way Space may have been started here, for stopping and removing."""
    if not _serves(places):
        return []
    return [Launchd(places)] if sys.platform == "darwin" else [Systemd(places)]


def start(places: Places) -> Plain | Systemd | Launchd:
    manager = choose(places)
    if manager.kind == "plain":
        for other in every(places):
            if other.installed():
                other.remove()                  # it would start a second one at the next login
    manager.start(settings.load(places)["start_at_login"])
    return manager


def stop(places: Places) -> bool:
    """Stop the Space of this state folder, whichever way it was started. False when it won't end."""
    now = health.live(places) or health.leftover(places)
    for manager in every(places):
        if manager.installed():
            manager.stop()
    if processes.is_held(places.running_lock):
        now = health.live(places) or now
        processes.stop(now.get("pid"), now.get("mark"), STOP_SECONDS)
    if now:
        processes.stop(now.get("server_pid"), now.get("server_mark"), 5)
    return processes.wait_for(lambda: not processes.is_held(places.running_lock), 5)
