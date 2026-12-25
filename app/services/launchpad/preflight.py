"""Asks GitHub and Launchpad what a deploy would meet, and changes nothing."""

from __future__ import annotations

import argparse
import os
import threading
from pathlib import Path
from typing import Any

from app.services.launchpad.app_commands import _github, _launchpad
from app.services.launchpad.events import Stop, emit
from app.services.launchpad.flow import github_source
from app.services.launchpad.formats import DEFAULT_REMOTE
from app.services.launchpad.github_api import own_repo
from app.services.launchpad.launchpad_cli import (
    LaunchpadFailed,
    app_summary,
    launchpad_sizes,
    launchpad_url,
    size_label,
)
from app.services.launchpad.project_check import check
from app.services.launchpad.project_git import own_repos, read_git


def _preflight_github(project: Path, checked: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The connected GitHub account, and the repo a deploy would use."""
    config, fields = checked["config"] or {}, checked["fields"]
    github: dict[str, Any] = {"connected": False, "source": None}
    login = None
    gh = _github()
    source = github_source() if gh else None
    if gh is not None:
        try:
            status, user, headers = gh.call("GET", "/user")
            if status == 200 and isinstance(user, dict) and user.get("login"):
                login = str(user["login"])
                scopes = headers.get("x-oauth-scopes")
                have = sorted({s.strip() for s in scopes.split(",") if s.strip()}) if scopes is not None else None
                github = {"connected": True, "source": source, "login": login, "scopes": have,
                          "scopes_known": have is not None, "workflow_scope": None if have is None else "workflow" in have}
                if have is not None and "workflow" not in have:
                    github["fix"] = Stop("github_workflow_scope").fix
            else:
                code = "github_token_invalid" if status in (401, 403) else "github_unreachable"
                github = {"connected": False, "source": source, "error": code,
                          "fix": Stop(code).fix}
        except Stop as stop:
            github = {"connected": False, "source": source, "error": stop.code}

    repo: dict[str, Any] = {"branch": fields["repo"]["branch"]}
    recorded = config.get("repo")
    origin = checked["git"].get("origin_github")
    try:
        if recorded:
            repo.update(mode="recorded", full_name=recorded["full_name"],
                        remote=recorded.get("remote") or DEFAULT_REMOTE,
                        own=recorded["full_name"] in own_repos(read_git(project)))
            if gh is not None and login:
                status, data = gh.repo(recorded["full_name"])
                repo.update(reachable=status == 200, can_push=bool((data.get("permissions") or {}).get("push")),
                            private=data.get("private"), default_branch=data.get("default_branch"))
            return github, repo

        full, remote, status, data = own_repo(gh, read_git(project)) if login else (None, None, None, {})
        if remote != DEFAULT_REMOTE and origin:
            repo.update(origin=origin, origin_reachable=status == 200 if status else None, is_admin=bool(full),
                        default_branch=data.get("default_branch"))
        if full:
            repo.update(mode="remote" if remote == DEFAULT_REMOTE else "origin", full_name=full, remote=remote,
                        is_admin=True, default_branch=data.get("default_branch"))
            return github, repo
        name = fields["repo"]["new_repo_name"]
        repo.update(mode="new", remote=DEFAULT_REMOTE, new_repo_name=name,
                    reason=("You don't administer the project's origin" if origin and repo.get("origin_reachable")
                            else "The project's origin can't be reached with the connected account" if origin
                            else "The project has no GitHub remote"))
        if login:
            full = f"{login}/{name}"
            repo.update(full_name=full, exists=gh.repo(full)[0] == 200)
    except Stop as stop:
        repo["error"] = stop.code
    return github, repo


def _preflight_launchpad(checked: dict[str, Any], name: str | None) -> dict[str, Any]:
    """The linked app's live state, or whether the app name is free."""
    config, fields = checked["config"] or {}, checked["fields"]
    launchpad: dict[str, Any] = {"key": bool(os.environ.get("XO_API_KEY", "").strip()), "url": launchpad_url() or None}
    try:
        lp = _launchpad()
        launchpad["cli"] = True
        if config.get("app_id"):
            try:
                status = lp.call("app", "status", config["app_id"]) or {}
                app, release = status.get("app") or {}, status.get("release") or {}
                live = status.get("status") or {}
                launchpad["app"] = {**app_summary(app), "exists": True,
                                    "release": release.get("number"), "rollout": release.get("rollout_status"),
                                    "last_deploy_at": release.get("finished_at") or release.get("created_at"),
                                    "ready": (live.get("replicas") or {}).get("available"),
                                    "desired": (live.get("replicas") or {}).get("desired"),
                                    "size": app.get("size"), "size_label": size_label(app.get("size")),
                                    "storage": app.get("storage")}
                declared = [e["name"] for e in fields["env"]]
                if declared:
                    present = {v.get("key") for v in (lp.call("app", "env", "list", config["app_id"]) or {})
                               .get("vars") or []}
                    launchpad["env_set"] = {name: name in present for name in declared}
            except LaunchpadFailed as exc:
                if not exc.not_found:
                    raise exc.stop("launchpad_unreachable") from None
                launchpad["app"] = {"id": config["app_id"], "name": config.get("name"), "exists": False}
        else:
            wanted = name or fields["name"]["value"]
            same = next((a for a in lp.apps() if a.get("name") == wanted), None)
            if same:
                launchpad["same_name"] = app_summary(same)
            launchpad["name_free"] = same is None
            launchpad["sizes"] = launchpad_sizes()
    except Stop as stop:
        launchpad["error"] = stop.code
        launchpad.setdefault("cli", stop.code != "launchpad_cli_missing")
    except LaunchpadFailed as exc:
        launchpad["error"] = exc.stop("launchpad_unreachable").code
    return launchpad


def preflight(args: argparse.Namespace) -> None:
    """What a deploy would meet, asked of GitHub and Launchpad without
    changing anything: the connected account and its scopes, the repo the
    deploy would use (or create), and the linked app's live state. The two
    services are asked at the same time, and each part reports its own
    error, so one service being down still shows the other."""
    project = Path(args.project).resolve()
    checked = check(project)
    found: dict[str, Any] = {}

    def ask_launchpad() -> None:
        try:
            found["launchpad"] = _preflight_launchpad(checked, args.name)
        except Exception as exc:  # noqa: BLE001 - reported as this part's error
            found["launchpad"] = {"error": "internal", "detail": exc.__class__.__name__}

    worker = threading.Thread(target=ask_launchpad, name="preflight-launchpad", daemon=True)
    worker.start()
    github, repo = _preflight_github(project, checked)
    worker.join()
    launchpad = found["launchpad"]
    same = launchpad.get("same_name")
    if same is not None:
        same["linkable"] = same.get("source") == "github" and same.get("repo") == repo.get("full_name")
    emit("result", preflight={"state": checked["state"], "github": github, "repo": repo, "launchpad": launchpad})
