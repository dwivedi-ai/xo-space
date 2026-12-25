"""A project's GitHub issues (``/api/xo-projects/{id}/github/issues``).

GitHub is read-only to this system, and the poller is the mirror's only writer; this route reads it.
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Query

from app.schemas.projects.activity import (
    GithubIssue,
    GithubIssueAssignee,
    GithubIssuesResponse,
    GithubMirrorError,
)
from routers.cowork_agent.bff._visualizer_errors import _require_project
from services.cowork_agent import github_poller
from services.cowork_agent.visualizer.workitem_projection import (
    ISSUE_STATE_REASONS as _ISSUE_STATE_REASONS,
    ISSUE_STATES as _ISSUE_STATES,
    mirror_issues,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _issue_choice(
    row: dict, field: str, allowed: frozenset[str],
) -> Optional[str]:
    """A mirror row's enum value, or ``None`` when this Space doesn't know it.

    ``None``, not ``open``: inventing a state for a row we cannot read would
    be a claim about the issue."""
    raw = row.get(field)
    if raw is None or str(raw) in allowed:
        return raw if raw is None else str(raw)
    logger.warning(
        "mirror row %s carries %s %r, which is not one of %s; serving none.",
        row.get("node_id") or "<no id>", field, raw, sorted(allowed),
    )
    return None


#: The cold-mirror fetch's bounds (issuesplan I1/Phase 2).
_COLD_FETCH_PAGES = 1

#: **Eight seconds**, chosen against the two facts that bound it: the poller
#: runs on a 60 s interval, so a caller who times out here waits at most one
#: tick for the same data to arrive anyway; and the ``gh`` client carries its
#: own timeout, so this is the ceiling on the *request*, not on the subprocess.
_COLD_FETCH_TIMEOUT_S = 8.0


def _issues_state(
    *,
    repo: Optional[str],
    mirror: Optional[dict],
    error: Optional[GithubMirrorError],
    rows: int,
) -> str:
    """Which of the empty states this answer is (issuesplan I3)."""
    if not repo:
        return "no_remote"
    if rows:
        return "ok"
    if error is not None:
        return "error"
    doc = mirror or {}
    if doc.get("issues_enabled") is False:
        return "issues_disabled"
    if not doc.get("fetched_at"):
        return "never_polled"
    return "empty"


def _issue_number(row: dict) -> int:
    """A row's issue number, or ``0`` when it does not have a usable one."""
    number = row.get("number")
    if isinstance(number, int) and not isinstance(number, bool) and number > 0:
        return number
    return 0


def _issue_model(row: dict) -> GithubIssue:
    """One mirror row on the wire, tolerating a row that is not quite right."""
    node_id = str(row.get("node_id") or "")
    assignees = []
    raw_assignees = row.get("assignees")
    for person in raw_assignees if isinstance(raw_assignees, list) else []:
        if not isinstance(person, dict):
            continue
        login = person.get("login")
        if isinstance(login, str) and login:
            avatar = person.get("avatar_url")
            assignees.append(GithubIssueAssignee(
                login=login,
                avatar_url=avatar if isinstance(avatar, str) else None,
            ))
    labels = row.get("labels")
    return GithubIssue(
        node_id=node_id,
        number=_issue_number(row),
        title=str(row.get("title") or ""),
        state=_issue_choice(row, "state", _ISSUE_STATES),
        state_reason=_issue_choice(row, "state_reason", _ISSUE_STATE_REASONS),
        assignees=assignees,
        # ``None`` on a row written before the poll fetched labels: an empty
        # list would be the claim that the issue has none.
        labels=(
            [str(x) for x in labels] if isinstance(labels, list) else None
        ),
        url=str(row.get("url") or ""),
        updated_at=row.get("updated_at") if isinstance(row.get("updated_at"), str) else None,
        author=_issue_author(row.get("author")),
        comment_count=(
            row["comment_count"]
            if isinstance(row.get("comment_count"), int)
            and not isinstance(row.get("comment_count"), bool) else None
        ),
    )


def _issue_author(value: object) -> Optional[GithubIssueAssignee]:
    """A mirror row's ``author``, or ``None``."""
    if not isinstance(value, dict) or not isinstance(value.get("login"), str) or not value["login"]:
        return None
    avatar = value.get("avatar_url")
    return GithubIssueAssignee(login=value["login"], avatar_url=avatar if isinstance(avatar, str) else None)


@router.get(
    "/api/xo-projects/{project_id}/github/issues",
    response_model=GithubIssuesResponse,
)
async def project_github_issues(
    project_id: str,
    refresh: bool = Query(
        default=False,
        description=(
            "Force a refresh before answering, even when the mirror is warm. "
            "The cold-mirror fetch below happens without it."
        ),
    ),
) -> GithubIssuesResponse:
    """The GitHub issue mirror for this project."""
    scope = _require_project(project_id)
    mirror = scope.read_github_mirror()

    # **The cold-mirror fetch (I1).** Before this, the first request for a
    # project's issues could only ever answer "nothing": the mirror is written
    # by the background loop, so data appeared on a *later* request, >=60s on,
    # and >=80s after a restart.
    if refresh or not (mirror or {}).get("fetched_at"):
        outcome = await github_poller.poll_project_now(
            project_id,
            max_pages_override=_COLD_FETCH_PAGES,
            timeout=_COLD_FETCH_TIMEOUT_S,
        )
        if outcome.polled:
            mirror = scope.read_github_mirror()
    rows = sorted(
        mirror_issues(mirror).values(),
        key=lambda row: (str(row.get("updated_at") or ""), _issue_number(row)),
        reverse=True,
    )
    models = [_issue_model(row) for row in rows]

    error = None
    raw_error = (mirror or {}).get("error")
    if isinstance(raw_error, dict) and isinstance(raw_error.get("kind"), str):
        error = GithubMirrorError(
            kind=str(raw_error.get("kind")),
            message=str(raw_error.get("message") or raw_error.get("kind")),
            at=raw_error.get("at") if isinstance(raw_error.get("at"), str) else None,
        )

    fetched_at = (mirror or {}).get("fetched_at")
    repo = scope.github_repo()
    return GithubIssuesResponse(
        project_id=project_id,
        # The project's own remote, not the mirror's ``repo``: they differ
        # exactly when the remote has changed under a mirror the poller has not
        # reseeded yet, and the honest answer to "which repo is this project"
        # is the project's.
        repo=repo,
        fetched_at=fetched_at if isinstance(fetched_at, str) else None,
        error=error,
        issues=models,
        untracked=sum(1 for row in models if row.state == "open"),
        state=_issues_state(
            repo=repo, mirror=mirror, error=error, rows=len(models),
        ),
    )
