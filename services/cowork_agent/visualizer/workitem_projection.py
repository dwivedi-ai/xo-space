"""What the GitHub issue list needs to read the mirror's rows.

Work items themselves are gone; ``.xo/workitems.json`` files written by older
versions stay on disk and nothing reads them."""

from __future__ import annotations

from collections.abc import Mapping

#: GitHub's own vocabulary for an issue. A mirror row with another value is
#: served as unknown.
ISSUE_STATES: frozenset[str] = frozenset({"open", "closed"})
ISSUE_STATE_REASONS: frozenset[str] = frozenset(
    {"completed", "not_planned", "reopened"}
)


def mirror_issues(mirror: object) -> dict[str, dict]:
    """The ``issues`` map of a mirror document, or ``{}``."""
    if not isinstance(mirror, Mapping):
        return {}
    issues = mirror.get("issues")
    if not isinstance(issues, Mapping):
        return {}
    return {
        str(key): dict(row)
        for key, row in issues.items()
        if isinstance(row, Mapping)
    }
