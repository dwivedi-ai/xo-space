"""What a saved job may look like: checks one before it is kept."""

from __future__ import annotations

import math
import re
import secrets
from datetime import datetime, timedelta
from typing import Any, Mapping, Optional

from app.core.commands import CommandSpec
from app.services.schedules.clock import advance, parse_stamp, stamp
from app.core.environment import ENV_WATCHER_INTERVAL, watcher_tick_interval_seconds as tick_interval_seconds

#: A job's name; an agent job's title (its threads are named after it).
NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$"
NAME_MAX = 64
_NAME_RE = re.compile(NAME_PATTERN)
KIND_COMMAND = "command"
KIND_AGENT = "agent"
_DEFINITION_KEYS = frozenset(
    {"kind", "name", "description", "command", "every_seconds", "first_run_at", "project_id", "enabled"}
)
_AGENT_KEYS = frozenset(
    {"kind", "name", "description", "chat", "prompt", "agent", "model", "effort", "every_seconds", "first_run_at",
     "enabled"}
)
#: An agent job's prompt: what each run is asked, as the owner's words.
PROMPT_MAX = 20_000
#: An agent job's chat id, agent, model or effort.
FIELD_MAX = 200
#: Each kind's own keys: a change of kind drops the old kind's.
_COMMAND_ONLY = frozenset({"command", "project_id"})
_AGENT_ONLY = frozenset({"kind", "chat", "prompt", "agent", "model", "effort", "utc_offset", "created_by",
                         "approved_by"})
PERSON = {"kind": "person"}


# ── Definitions ──────────────────────────────────────────────────────────────

def validate_definition(payload: Any) -> dict:
    """Return a normalised definition (no id, no timestamps) or raise ValueError.

    The command is validated by ``CommandSpec.from_json`` — the same door the
    skill catalog and manifests use — and stored back as ``argv``, so the
    tick only ever sees a list. ``timeout`` is mandatory here even though the
    executor allows ``None``: a job without one could hold its running flag
    forever.

    An agent job (``kind: "agent"``) is checked for its shape only: whether
    its chat exists and its agent, model and effort are real is storm's to
    say (it checks them before it saves one, and again at each fire).
    """
    if not isinstance(payload, Mapping):
        raise ValueError("job must be a JSON object")
    kind = payload.get("kind", KIND_COMMAND)
    if kind not in (KIND_COMMAND, KIND_AGENT):
        raise ValueError(f'kind must be "{KIND_COMMAND}" or "{KIND_AGENT}"')
    if kind == KIND_AGENT:
        return _validate_agent(payload)
    unknown = set(payload) - _DEFINITION_KEYS
    if unknown:
        raise ValueError(f"unknown job keys: {sorted(unknown)}")
    name, description = _name(payload), _description(payload)
    if "command" not in payload:
        raise ValueError("command is required (a JSON object: argv, timeout, optional cwd/env)")
    spec = CommandSpec.from_json(payload["command"])  # CommandSpecError is a ValueError
    if spec.timeout is None:
        raise ValueError("command.timeout is required: a scheduled job without one could run forever")
    every = _every(payload)
    first_run_at, _offset = _first_run_at(payload)
    project_id = payload.get("project_id")
    if project_id is not None and (not isinstance(project_id, str) or not project_id):
        raise ValueError("project_id must be a non-empty string when given")
    enabled = _enabled(payload)
    command: dict[str, Any] = {"argv": spec.argv, "timeout": spec.timeout}
    if spec.cwd is not None:
        command["cwd"] = spec.cwd
    if spec.env is not None:
        command["env"] = spec.env
    return {
        "name": name,
        "description": description,
        "project_id": project_id,
        "command": command,
        "every_seconds": every,
        "first_run_at": first_run_at,
        "enabled": enabled,
    }


def _validate_agent(payload: Mapping[str, Any]) -> dict:
    unknown = set(payload) - _AGENT_KEYS
    if unknown:
        raise ValueError(f"unknown job keys: {sorted(unknown)}")
    name, description = _name(payload), _description(payload)
    chat = payload.get("chat")
    if not isinstance(chat, str) or not chat.strip() or len(chat) > FIELD_MAX:
        raise ValueError("chat is required: the id of the project chat whose threads run this job "
                         "(GET /api/chat/chats lists them)")
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt is required: what each run asks the agent, in the owner's words")
    if len(prompt) > PROMPT_MAX:
        raise ValueError(f"prompt may hold at most {PROMPT_MAX} characters")
    chosen = {}
    for key in ("agent", "model", "effort"):
        value = payload.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > FIELD_MAX):
            raise ValueError(f"{key} must be a non-empty string of at most {FIELD_MAX} characters when given")
        chosen[key] = value
    every = _every(payload)
    first_run_at, offset = _first_run_at(payload)
    return {
        "kind": KIND_AGENT,
        "name": name,
        "description": description,
        "chat": chat,
        "prompt": prompt,
        **chosen,
        "every_seconds": every,
        "first_run_at": first_run_at,
        # The offset first_run_at was given in, so a run's time reads as the owner wrote it.
        "utc_offset": offset,
        "enabled": _enabled(payload),
    }


def _name(payload: Mapping[str, Any]) -> str:
    name = payload.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError("name must be 1-64 characters: letters, digits, space, '_', '.', '-'")
    return name


def _description(payload: Mapping[str, Any]) -> Optional[str]:
    description = payload.get("description")
    if description is not None and not isinstance(description, str):
        raise ValueError("description must be a string when given")
    return description


def min_every_seconds() -> int:
    """The shortest interval a job may repeat at: the watcher's tick, in whole seconds."""
    return max(1, math.ceil(tick_interval_seconds()))


def _every(payload: Mapping[str, Any]) -> Optional[int]:
    every = payload.get("every_seconds")
    if every is not None and (isinstance(every, bool) or not isinstance(every, int) or every < 1):
        raise ValueError("every_seconds must be a positive integer, or null for a job that does not repeat")
    tick = tick_interval_seconds()
    if every is not None and every < tick:
        # The scheduler looks once per tick; a shorter interval is polling,
        # not scheduling, and could not be honoured.
        raise ValueError(
            f"every_seconds={every} is shorter than the watcher tick interval "
            f"({tick:g}s): that is polling, not scheduling. Raise every_seconds or "
            f"lower {ENV_WATCHER_INTERVAL}."
        )
    return every


def _first_run_at(payload: Mapping[str, Any]) -> tuple[Optional[str], str]:
    """The anchor as a UTC stamp, and the UTC offset it was given in."""
    first_run_at = payload.get("first_run_at")
    if first_run_at is None:
        return None, "+00:00"
    # Where the grid starts, or, with every_seconds null, the one instant a
    # one-time job runs. Must carry a UTC offset: the server clock is UTC
    # (Docker), so a naive "19:00" would silently mean the wrong hour.
    # Stored normalised to UTC; a past anchor is fine (see first_slot).
    if not isinstance(first_run_at, str) or not first_run_at.strip():
        raise ValueError(
            "first_run_at must be an ISO-8601 timestamp string with a UTC offset, "
            "e.g. 2026-09-14T19:00:00+05:30"
        )
    try:
        anchor = datetime.fromisoformat(first_run_at.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            f"first_run_at is not an ISO-8601 timestamp ({first_run_at!r}): "
            f"use e.g. 2026-09-14T19:00:00+05:30"
        ) from exc
    if anchor.tzinfo is None:
        raise ValueError(
            "first_run_at needs a UTC offset (+05:30, or Z): the server clock is "
            "UTC and a naive time would mean the wrong hour"
        )
    return stamp(anchor), _offset_text(anchor.utcoffset() or timedelta(0))


def _offset_text(offset: timedelta) -> str:
    minutes = int(offset.total_seconds() // 60)
    sign = "-" if minutes < 0 else "+"
    hours, rest = divmod(abs(minutes), 60)
    return f"{sign}{hours:02d}:{rest:02d}"


def _enabled(payload: Mapping[str, Any]) -> bool:
    enabled = payload.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    return enabled


def is_agent(job: Mapping[str, Any]) -> bool:
    return job.get("kind") == KIND_AGENT


def _new_id(name: str, taken: Mapping[str, Any]) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32] or "job"
    while True:
        candidate = f"{slug}-{secrets.token_hex(3)}"
        if candidate not in taken:
            return candidate


def first_slot(job: Mapping[str, Any], now: datetime) -> Optional[datetime]:
    """Where this job's grid starts.

    A job that does not repeat (``every_seconds`` null) is one-time when it
    has ``first_run_at``: due at that instant, so a time already past is due
    at once. Without it, it is manual only and has no slot (``None``).

    A repeating job with ``first_run_at``: that instant if it is still ahead
    (or exactly now), else the first slot strictly after ``now`` on the grid
    it defines — so "every Monday 19:00" can be anchored to *last* Monday and
    still land on the coming one. Without it: one interval from now.
    """
    anchor = job.get("first_run_at")
    if job.get("every_seconds") is None:
        return parse_stamp(anchor) if anchor else None
    every = int(job["every_seconds"])
    if anchor:
        first = parse_stamp(anchor)
        return first if first >= now else advance(first, every, now)
    return now + timedelta(seconds=every)
