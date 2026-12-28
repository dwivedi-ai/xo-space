"""The form of every name, id, path and address that a deploy accepts."""

from __future__ import annotations

import re

DEFAULT_REMOTE = "launchpad"
USER_AGENT = "xo-space-launchpad/1"

NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,23}[a-z0-9])?\Z")
ENV_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
APP_ID_RE = re.compile(r"[0-9A-Za-z-]{8,64}\Z")
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,99}\Z")
FULL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}\Z")
REPO_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,100}\Z")
REMOTE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
HEALTH_RE = re.compile(r"/[\x21-\x7e]{0,199}\Z")
SHA_RE = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?\Z")
WORKFLOW_RE = re.compile(r"\.github/workflows/launchpad-[a-z0-9-]+\.ya?ml\Z")

#: Where a Launchpad workflow says which app it deploys, most decisive first:
#: the image it pushes (``IMAGE: <registry>/<slug>/app``; Launchpad deploys
#: the app whose registry project receives it), the header Launchpad writes,
#: the workflow's name.
_WORKFLOW_SLUG = (
    re.compile(r"^\s*IMAGE:\s*['\"]?[^\s'\"]*/([a-z0-9][a-z0-9-]*)/app['\"]?\s*$", re.MULTILINE),
    re.compile(r"^#\s*Managed by XO Launchpad for app ([a-z0-9][a-z0-9-]*)", re.MULTILINE),
    re.compile(r"^name:\s*['\"]?launchpad\s+([a-z0-9][a-z0-9-]*)", re.MULTILINE | re.IGNORECASE),
)


def workflow_slug(text: str | None) -> str | None:
    """The slug of the Launchpad app a workflow's text says it deploys, or None."""
    for pattern in _WORKFLOW_SLUG:
        match = pattern.search(text or "")
        if match:
            return match.group(1)
    return None
