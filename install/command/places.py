"""Where everything is. Nothing else in this package builds a path of its own."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

#: The unpacked download this code belongs to: <root>/app/install/command/places.py
OWN_ROOT = Path(__file__).resolve().parents[3]


class Problem(Exception):
    """Something the person can read and act on. The command prints it and exits 1."""


def read_json(path: Path) -> dict[str, Any]:
    """The file's contents; {} when it is missing or isn't a JSON object."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """Write the whole file or leave the old one: never half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, mode)
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise


def write_json(path: Path, data: dict[str, Any]) -> None:
    write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def version_of(root: Path) -> str | None:
    try:
        return (root / "VERSION").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


class Places:
    def __init__(self, programs: Path, state: Path) -> None:
        self.programs = programs
        self.state = state

    # ── programs ─────────────────────────────────────────────────────────
    @property
    def pointer(self) -> Path:
        return self.programs / "install.json"

    @property
    def versions(self) -> Path:
        return self.programs / "versions"

    @property
    def current(self) -> Path:
        return self.programs / "current"

    @property
    def link(self) -> Path:
        return Path.home() / ".local" / "bin" / "xo-space"

    def root(self) -> Path:
        """The unpacked version in use; this code's own when nothing is installed (a container, a trial)."""
        return self.current.resolve() if self.current.exists() else OWN_ROOT

    def version(self) -> str | None:
        return version_of(self.root())

    def launcher(self) -> Path:
        """The path a service keeps: it follows ``current``, so an update doesn't change it."""
        return (self.current if self.current.exists() else OWN_ROOT) / "bin" / "xo-space"

    @property
    def name(self) -> str:
        """The service's name; an install in another folder gets its own, so two never share one."""
        if self.programs == default_programs():
            return "xo-space"
        return "xo-space-" + hashlib.sha256(str(self.programs).encode()).hexdigest()[:8]

    # ── state ────────────────────────────────────────────────────────────
    @property
    def own(self) -> Path:
        return self.state / "install"

    def keep_private(self) -> None:
        """Backups and the log hold what the person wrote: other users of this machine can't look in."""
        for folder in (self.own, self.log.parent):
            folder.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                folder.chmod(0o700)

    @property
    def settings(self) -> Path:
        return self.own / "settings.json"

    @property
    def running_lock(self) -> Path:
        return self.own / "running.lock"

    @property
    def command_lock(self) -> Path:
        return self.own / "command.lock"

    @property
    def live(self) -> Path:
        return self.own / "state.json"

    @property
    def journal(self) -> Path:
        return self.own / "update.json"

    @property
    def backups(self) -> Path:
        return self.own / "backups"

    @property
    def stop_requested(self) -> Path:
        """Written by the server when someone stops Space from the web page."""
        return self.own / "stop-requested"

    @property
    def log(self) -> Path:
        return self.state / "logs" / "xo-space.log"

    @property
    def env_file(self) -> Path:
        return self.state / "settings" / "space.env"

    @property
    def database(self) -> Path:
        return self.state / "engine" / "xo.db"

    @property
    def engine_lock(self) -> Path:
        """Held by any running Space server on this state folder, one the older installer started included."""
        return self.state / "run" / "engine.lock"


def default_programs() -> Path:
    return Path.home() / ".local" / "share" / "xo-space"


def _folder(variable: str) -> Path | None:
    value = (os.environ.get(variable) or "").strip()
    return Path(os.path.abspath(os.path.expanduser(value))) if value else None


def find() -> Places:
    """The places of the install this command belongs to."""
    installed_here = OWN_ROOT.parent.parent if OWN_ROOT.parent.name == "versions" else None
    programs = installed_here or _folder("XO_SPACE_HOME") or default_programs()
    recorded = read_json(programs / "install.json").get("state")
    state = _folder("QUIRQ_STATE_ROOT") or (Path(recorded) if recorded else None) or Path.home() / ".quirq"
    return Places(programs, state)


def old_install() -> dict[str, Any]:
    """What an earlier install.sh (or a Space of any kind) last recorded about itself, if it is still there."""
    config = _folder("XDG_CONFIG_HOME") or Path.home() / ".config"
    found = read_json(config / "quirq" / "install.json")
    state = found.get("state_root")
    return found if state and Path(state).is_dir() else {}


def old_pointer() -> Path:
    return (_folder("XDG_CONFIG_HOME") or Path.home() / ".config") / "quirq" / "install.json"
