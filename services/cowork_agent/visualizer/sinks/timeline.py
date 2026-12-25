"""``timeline.jsonl`` sink — append-only event log with rotation."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Iterable, Optional

from services.cowork_agent.visualizer.atomic_write import append_jsonl
from services.cowork_agent.visualizer.ingest.events import (
    Event,
    FileTouched,
    SessionFirstSeen,
    TaskCreated,
    TaskStatusChanged,
)

logger = logging.getLogger(__name__)


_TIMELINE_FILE = Path("timeline.jsonl")
_ROTATE_BYTES = 8 * 1024 * 1024  # 8 MB
_MAX_ROTATIONS_KEEP = 5

# The runtime home is ``~/.quirq/projects/<pid>/``, so its folder name is the
# pid. A project with no pid yet is keyed by its folder name and gets none.
_PID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _envelope(line: dict, pid: Optional[str]) -> dict:
    """``ts`` and ``type`` first, then ``pid``, then the event's own fields."""
    head = {"ts": line.get("ts"), "type": line.get("type")}
    if pid:
        head["pid"] = pid
    return {**head, **{k: v for k, v in line.items() if k not in head}}


def _emit_event(ev: Event) -> Optional[dict]:
    """Translate one internal event to the timeline-schema vocab.

    Returns ``None`` for events that don't correspond to a timeline
    type — caller skips them.
    """
    base = {
        "ts": ev.ts,
        "session_id": ev.native_session_id,
        "runtime": ev.runtime,
    }
    if isinstance(ev, SessionFirstSeen):
        return {**base, "type": "session.started"}
    if isinstance(ev, TaskCreated):
        return {
            **base,
            "type": "todo.added",
            "todo": {
                "id": ev.task_id,
                "content": ev.content,
                "status": "pending",
            },
        }
    if isinstance(ev, TaskStatusChanged):
        # ``todo.completed`` is kept as its own type rather than folded into
        # the generic one: it is the type readers, docs and the ``?types=``
        # filter already know, and completion is the transition worth naming.
        if ev.status == "completed":
            return {**base, "type": "todo.completed", "todo_id": ev.task_id}
        return {
            **base,
            "type": "todo.status_changed",
            "todo_id": ev.task_id,
            "status": ev.status,
        }
    if isinstance(ev, FileTouched):
        return {
            **base,
            "type": "file.created" if ev.created else "file.edited",
            "path": ev.relative_path,
        }
    return None


def _rotate_if_needed(root: Path) -> None:
    path = root / _TIMELINE_FILE
    if not path.is_file():
        return
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size < _ROTATE_BYTES:
        return

    # Atomic rename to a timestamped rotation.
    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rotated = path.with_name(f"timeline.{stamp}.jsonl")
    try:
        path.rename(rotated)
    except OSError as exc:
        logger.warning("timeline rotate failed: %s", exc)
        return

    # Prune older rotations.
    rotations = sorted(path.parent.glob("timeline.*.jsonl"))
    for old in rotations[:-_MAX_ROTATIONS_KEEP]:
        try:
            old.unlink()
        except OSError as exc:
            logger.warning("timeline rotation prune failed for %s: %s", old, exc)


def apply(root: Path, events: Iterable[Event], *, project_id: Optional[str] = None) -> list[dict]:
    """Append timeline events for this project's events.

    Given ``project_id`` (the project's folder name), the same lines are also
    appended to the Space timeline, tagged with it, so the Space timeline
    carries every event a project timeline does: the watcher's, and the todo
    events their store writes.
    """
    _rotate_if_needed(root)

    pid = root.name if _PID_RE.fullmatch(root.name) else None
    lines: list[dict] = []
    for ev in events:
        rendered = _emit_event(ev)
        if rendered is not None:
            lines.append(_envelope(rendered, pid))

    if not lines:
        return []

    append_jsonl(root / _TIMELINE_FILE, lines)
    if project_id:
        _append_to_space_timeline(lines, project_id)
    return lines


def _append_to_space_timeline(lines: list[dict], project_id: str) -> None:
    """Best effort: the project's own line is already written."""
    # Imported here so importing a sink never pulls in the workspace tier.
    from services.cowork_agent.visualizer.workspace import timeline as space_timeline

    try:
        space_timeline.apply(lines, project_id=project_id)
    except Exception:  # noqa: BLE001 - never fail the write the line describes
        logger.warning("Space timeline append failed for %s", project_id, exc_info=True)


def apply_quiet(
    root: Optional[Path], events: Iterable[Event], *, project_id: Optional[str] = None,
) -> list[dict]:
    """:func:`apply`, for a caller whose write has already succeeded."""
    if root is None:
        return []
    try:
        return apply(root, events, project_id=project_id)
    except Exception:  # noqa: BLE001 - see the docstring; never fail the write
        logger.warning("timeline append failed for %s", root, exc_info=True)
        return []
