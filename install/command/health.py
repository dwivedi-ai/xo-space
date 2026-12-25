"""Whether Space runs and answers."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from command import processes
from command.places import Places, read_json

START_SECONDS = 120.0
#: A server that ended this often before it once answered won't start.
TRIES = 3

_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # this machine is never behind a proxy


def ask(url: str, method: str = "GET", timeout: float = 5.0, body: dict | None = None) -> Any:
    """The JSON a Space address answers with; raises OSError or ValueError."""
    data = json.dumps(body).encode() if body is not None else b"" if method != "GET" else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Accept": "application/json",
                                                                              "Content-Type": "application/json"})
    with _direct.open(request, timeout=timeout) as answer:
        return json.load(answer)


def live(places: Places) -> dict[str, Any]:
    """What the running supervisor says about itself; {} when none runs."""
    return read_json(places.live) if processes.is_held(places.running_lock) else {}


def leftover(places: Places) -> dict[str, Any]:
    """The same, for a server that still runs although its supervisor was killed; {} when there is none."""
    left = read_json(places.live)
    return left if processes.is_same(left.get("server_pid"), left.get("server_mark")) else {}


def answers(url: str, server_pid: int | None) -> bool:
    """Whether the server we started is healthy at ``url``, and not another program that has the port."""
    try:
        if ask(f"{url}/health").get("status") != "healthy":
            return False
    except (OSError, ValueError, AttributeError):
        return False
    try:
        return ask(f"{url}/space/server/status").get("pid") in (server_pid, None)
    except urllib.error.HTTPError:
        return True                     # a version without that address
    except (OSError, ValueError, AttributeError):
        return False


def state(places: Places) -> dict[str, Any]:
    """{"state": "running" | "starting" | "stopped", "url", "version", …}"""
    now = live(places)
    if not now:
        return {"state": "stopped", "version": places.version(), "url": None}
    running = now.get("phase") == "running" and answers(now["url"], now.get("server_pid"))
    return {"state": "running" if running else "starting", "version": now.get("version"), "url": now.get("url"),
            "pid": now.get("pid"), "server_pid": now.get("server_pid"), "exits": now.get("exits", 0),
            "since": now.get("since"), "foreground": now.get("foreground", False)}


def wait(places: Places, still_there: Callable[[], bool] = lambda: True, seconds: float = START_SECONDS) -> str | None:
    """None once Space is healthy, else one sentence saying why it isn't."""
    deadline = time.monotonic() + seconds
    grace = time.monotonic() + 60.0             # a busy machine may need long until the supervisor has the lock
    while time.monotonic() < deadline:
        now = state(places)
        if now["state"] == "running":
            return None
        if now.get("exits", 0) >= TRIES:
            return f"the server ended {now['exits']} times without starting up"
        if now["state"] == "stopped" and (not still_there() or time.monotonic() > grace):
            return "it ended right after it started"
        time.sleep(0.3)
    return f"it didn't answer within {seconds:.0f} seconds"
