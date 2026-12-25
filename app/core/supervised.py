"""The server under the new install's supervisor (``install/command/supervisor.py``).

The supervisor starts the server with ``XO_SPACE_SUPERVISED=1`` and starts it
again when it ends by itself, so a restart is only ending this process. A stop
leaves ``<state root>/install/stop-requested`` first, which tells the
supervisor not to start it again.
"""

from __future__ import annotations

import asyncio
import os
import signal
from pathlib import Path

from app.core.paths import ENV_FILE
from app.core.storage.paths import quirq_state_dir

_ending: set[asyncio.Task] = set()


def on() -> bool:
    return os.getenv("XO_SPACE_SUPERVISED") == "1"


def env_file() -> Path:
    """The settings file a person edits: a git checkout's ``.env``; ``settings/space.env`` in the state folder of an
    install from a download, whose own ``.env`` is replaced by every update."""
    if named := os.getenv("XO_SPACE_ENV_FILE", "").strip():
        return Path(named).expanduser()
    return quirq_state_dir() / "settings" / "space.env" if on() else ENV_FILE


def stop_file() -> Path:
    return quirq_state_dir() / "install" / "stop-requested"


def request_stop() -> None:
    """Tell the supervisor that this process ends for good; raises ``OSError`` when it can't be told."""
    path = stop_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()), encoding="utf-8")


def end_soon() -> None:
    """End this process once the current answer has had time to go out."""
    async def end() -> None:
        await asyncio.sleep(0.4)
        os.kill(os.getpid(), signal.SIGTERM)

    task = asyncio.get_running_loop().create_task(end())
    _ending.add(task)
    task.add_done_callback(_ending.discard)
