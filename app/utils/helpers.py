"""
Stateless utility helpers shared across the bridge.

Kept free of FastAPI / httpx imports so any module can use them without pulling
in server dependencies. Anything here is pure-Python and side-effect free
(except `parse_jsonl`, which reads from disk).
"""

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

# ── Time / id helpers ────────────────────────────────────────────────────────


def ms_to_iso(ms: int | float) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def short_id() -> str:
    return uuid.uuid4().hex[:8]


# ── Agent id normalization ───────────────────────────────────────────────────


_VALID_AGENT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$", re.IGNORECASE)
_INVALID_AGENT_ID_CHARS = re.compile(r"[^a-z0-9_-]+", re.IGNORECASE)
_LEADING_DASHES = re.compile(r"^-+")
_TRAILING_DASHES = re.compile(r"-+$")


def normalize_agent_id(value: str | None) -> str:
    """An agent id as session keys spell it: lower case, ``[a-z0-9_-]``, at most 64; ``main`` when empty."""
    if value is None:
        return "main"
    trimmed = value.strip()
    if not trimmed:
        return "main"
    normalized = trimmed.lower()
    if _VALID_AGENT_ID.fullmatch(normalized):
        return normalized
    cleaned = _INVALID_AGENT_ID_CHARS.sub("-", normalized)
    cleaned = _LEADING_DASHES.sub("", cleaned)
    cleaned = _TRAILING_DASHES.sub("", cleaned)
    cleaned = cleaned[:64]
    return cleaned if cleaned else "main"


# ── Files ────────────────────────────────────────────────────────────────────


def parse_jsonl(path: Path) -> list[dict]:
    lines = []
    with open(path, "r") as f:
        for line in f:
            line = line.strip()
            if line:
                lines.append(json.loads(line))
    return lines


# ── Workspace-context preamble ───────────────────────────────────────────────
#
# The xo-coworker frontend prepends a "Project context" block to user prompts
# in project-scoped chats (use-chat.ts) so the model knows about AGENTS.md
# and the boot ritual. The model needs that text — it stays on disk in the
# JSONL — but rendering it as part of the user bubble in the UI is noisy and
# makes the first user message look like a "skill" injection. Strip it from
# the visible text wherever we surface user-facing strings (message
# conversion, title derivation).
#
# The marker is stable across preamble revisions; only the body text below
# the header has changed over time.
_WORKSPACE_PREAMBLE_MARKER = "\n\n---\n\n> **Project context**"


def strip_workspace_preamble(text: str) -> str:
    """Return text with the trailing workspace-context preamble removed."""
    if not text:
        return text
    idx = text.find(_WORKSPACE_PREAMBLE_MARKER)
    if idx < 0:
        return text
    return text[:idx].rstrip()


# ── Secret redaction / masking ───────────────────────────────────────────────


#: Settings whose value is a secret, by the form of the name: ``token`` or
#: ``authorization`` alone, ``ANTHROPIC_AUTH_TOKEN``, ``api_key``, ``botToken``,
#: ``signing-secret``, and headers written as one text. ``max_tokens`` is none.
_SENSITIVE_NAME = re.compile(
    r"(?i:(?:.*[_.\- ])?(?:token|key|apikey|secret|password|authorization|headers))|.*[a-z0-9](?:Token|Key|Secret|Password)")


def _mask_value(v: str) -> str:
    """Stars, with the first and last four characters kept once those are at most two fifths of the value."""
    if len(v) < 20:
        return "****"
    return v[:4] + "*" * (len(v) - 8) + v[-4:]


def _is_sensitive(name: object) -> bool:
    return isinstance(name, str) and _SENSITIVE_NAME.fullmatch(name) is not None


def _mask_sensitive(obj: object) -> object:
    """Recursively mask sensitive fields in a JSON-like structure."""
    if isinstance(obj, dict):
        return {
            k: (_mask_value(v) if isinstance(v, str) and _is_sensitive(k) else _mask_sensitive(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_mask_sensitive(item) for item in obj]
    return obj
