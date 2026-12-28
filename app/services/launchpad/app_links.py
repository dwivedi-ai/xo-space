"""Which Launchpad app belongs to which project on this machine."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from app.services.launchpad.events import Stop
from app.core.storage.atomic_write import write_json_atomic
from app.core.storage.flock import locked
from app.utils.timestamps import now_iso

#: Where the Space keeps which Launchpad app and repo each project folder was
#: linked to or deployed with on this machine: in its own state root, never in
#: the project, so a cloned repo can't write it.
LINKS_NAME = "links.json"


def links_path() -> Path:
    root = (os.environ.get("QUIRQ_STATE_ROOT") or "").strip() or os.path.join(os.path.expanduser("~"), ".quirq")
    return Path(os.path.expanduser(root)) / "launchpad" / LINKS_NAME


def _links() -> dict[str, Any]:
    try:
        data = json.loads(links_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def linked_here(project: Path) -> dict[str, Any] | None:
    """The app and repo this machine linked or deployed ``project`` with."""
    found = _links().get(str(project.resolve()))
    return found if isinstance(found, dict) else None


def vouched_app(project: Path, config: dict[str, Any] | None) -> bool:
    """Whether deploy.json's app is one this machine itself linked or
    deployed ``project`` with (the Space's record names the same app id)."""
    here = linked_here(project)
    app_id = (config or {}).get("app_id")
    return bool(app_id) and bool(here) and here.get("app_id") == app_id


def app_missing(project: Path, config: dict[str, Any]) -> "Stop":
    """deploy.json's app is not in the owner's Launchpad account. Launchpad
    answers the same 404 for a deleted app and for someone else's, so only
    the Space's own record can say which: an app this machine deployed was
    deleted; any other may be another account's, in a deploy.json that
    came with the code."""
    name = config.get("name") or config.get("app_id")
    message = (f"The app {name} in deploy.json no longer exists on Launchpad." if vouched_app(project, config)
               else f"The app {name} in deploy.json isn't in your Launchpad account: it was deleted, or it is "
                    "someone else's and deploy.json came with their code.")
    return Stop("app_missing", message, kind="needs", data={"app_id": config.get("app_id"), "name": config.get("name")},
                options=[{"id": "recreate", "label": "Recreate it"}, {"id": "unlink", "label": "Unlink"}])


def remember_link(project: Path, app_id: str | None, repo: str | None) -> None:
    """Record (``app_id`` and ``repo``) or forget (None) the project's link,
    written whole to a temp file then moved into place."""
    path = links_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = str(project.resolve())
    with locked(path):                          # two projects can finish deploying at once
        links = _links()
        if app_id and repo:
            links[key] = {"app_id": app_id, "repo": repo, "at": now_iso()}
        elif links.pop(key, None) is None:
            return
        write_json_atomic(path, links)
