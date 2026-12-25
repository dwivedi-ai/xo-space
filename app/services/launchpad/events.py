"""What a run says while it works: JSON events, one per line, the step it is in, and how it stops."""

from __future__ import annotations

import json
import time
from typing import Any

from app.services.launchpad.flow import flow, github_fix, step_title
from app.utils.timestamps import now_iso


# ── events ───────────────────────────────────────────────────────────────────

def emit(kind: str, **fields: Any) -> None:
    print(json.dumps({"type": kind, "ts": now_iso(), **{k: v for k, v in fields.items() if v is not None}}),
          flush=True)


def answer(**fields: Any) -> None:
    """A short run's ``result``, the body of its route: every field is sent,
    an empty one as null. Unlike ``emit``, which leaves out empty fields of
    progress events, a result's fields are the route's contract, and the UI
    rejects an answer that lacks one (``linked`` of apps, ``commit`` of link
    and unlink)."""
    print(json.dumps({"type": "result", "ts": now_iso(), **fields}), flush=True)


class Stop(Exception):
    """Ends the flow: an ``error``, or a ``needs`` decision for the owner. The
    message and fix default to flow.json's text for ``code``."""

    def __init__(self, code: str, message: str | None = None, *, kind: str = "error", fix: str | None = None,
                 data: dict[str, Any] | None = None, options: list[dict[str, str]] | None = None) -> None:
        info = flow()["failures"].get(code, {})
        self.code, self.kind = code, kind
        self.message = message or info.get("message") or code
        self.fix = fix or github_fix(code) or info.get("fix")
        self.data, self.options = data or {}, options
        super().__init__(self.message)


class Stopped(BaseException):
    """SIGTERM: the person stopped the deploy. A BaseException, so the
    executor stops the running command before it travels on (SIGTERM first:
    a git that is stopped removes its .lock files)."""


_current_step: str | None = None


class Step:
    """One flow.json step: emits running, then done / skipped / failed."""

    def __init__(self, step_id: str) -> None:
        self.id, self.title = step_id, step_title(step_id)
        self.message: str | None = None
        self.skipped = False
        self.started = time.monotonic()

    def __enter__(self) -> "Step":
        global _current_step
        _current_step = self.id
        self.started = time.monotonic()
        emit("step", step=self.id, title=self.title, status="running")
        return self

    def done(self, message: str) -> None:
        self.message = message

    def skip(self, message: str) -> None:
        self.message, self.skipped = message, True

    def __exit__(self, kind, exc, tb) -> bool:
        elapsed = round(time.monotonic() - self.started, 1)
        if kind is None:
            emit("step", step=self.id, title=self.title, status="skipped" if self.skipped else "done",
                 message=self.message, elapsed=elapsed)
        elif isinstance(exc, Stop):
            emit("step", step=self.id, title=self.title, status="waiting" if exc.kind == "needs" else "failed",
                 message=exc.message, elapsed=elapsed)
        else:
            emit("step", step=self.id, title=self.title, status="failed", elapsed=elapsed)
        return False


def progress(message: str, **data: Any) -> None:
    emit("progress", step=_current_step, message=message, data=data or None)


def warn(message: str) -> None:
    emit("warning", step=_current_step, message=message)
