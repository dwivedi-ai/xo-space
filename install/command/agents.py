"""Which agent answers here, and installing one. Space itself knows both; this only asks it.

No agent is named in this package: Space says which one it would like (install/README.md)."""

from __future__ import annotations

import time
import urllib.error
from typing import Any, Callable

from command import health
from command.places import Problem

INSTALL_SECONDS = 900.0


def read(url: str) -> dict[str, Any]:
    """{"choice": {"agent", "wanted", "state", "message"}, "runtimes": […]}; {} when Space doesn't say."""
    try:
        return health.ask(f"{url}/api/chat/runtimes", timeout=60)
    except (OSError, ValueError):
        return {}


def rows(answer: dict[str, Any]) -> list[tuple[str, str, bool]]:
    """(name, "ready" | "signed out" | "not installed", whether it is the one that answers)"""
    words = {"signed_in": "ready", "installed": "signed out", "not_installed": "not installed"}
    found = []
    for runtime in answer.get("runtimes") or []:
        state = (runtime.get("lifecycle") or {}).get("state")
        found.append((runtime["name"], words.get(state, state or "unknown"), bool(runtime.get("default"))))
    return found


def install(url: str, name: str, show: Callable[[str], None]) -> None:
    """Install agent ``name`` through Space and wait for it."""
    base = f"{url}/api/chat/runtimes/{name}"
    try:
        job = health.ask(f"{base}/install", "POST", timeout=60, body={})
        job = job.get("job", job)
        shown, deadline = 0, time.monotonic() + INSTALL_SECONDS
        while True:
            now = health.ask(f"{base}/jobs/{job['id']}", timeout=30)
            now = now.get("job", now)
            lines = _lines(now.get("log"))
            for line in lines[shown:]:
                show(line)
            shown = len(lines)
            if now["status"] != "running":
                break
            if time.monotonic() > deadline:
                raise Problem(f"Installing {name} takes longer than expected. It goes on; see: xo-space agent list")
            time.sleep(1)
    except urllib.error.HTTPError as exc:
        raise Problem(f"Space can't install {name}: {_reason(exc)}") from exc
    except (OSError, ValueError, KeyError) as exc:
        raise Problem(f"Installing {name} was cut off ({exc}).") from exc
    if now["status"] not in ("succeeded", "done", "ok"):
        raise Problem(f"Installing {name} failed: {now.get('error') or now.get('message') or now['status']}")


def _lines(log: Any) -> list[str]:
    if isinstance(log, str):
        return log.splitlines()
    return [str(line.get("text", line)) if isinstance(line, dict) else str(line) for line in log or []]


def _reason(exc: urllib.error.HTTPError) -> str:
    import json
    try:
        detail = json.load(exc).get("detail")
        return str(detail.get("message") if isinstance(detail, dict) else detail)
    except (ValueError, OSError, AttributeError):
        return f"error {exc.code}"
