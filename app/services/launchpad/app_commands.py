"""The short runs: watch a deploy, list the apps, link a project to one or unlink it."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from app.services.launchpad.app_links import app_missing, remember_link
from app.services.launchpad.deploy_json import (
    CONFIG_NAME,
    POINTER_KEYS,
    ordered_config,
    read_config,
    write_config,
)
from app.services.launchpad.detect import env_names, slug_name
from app.services.launchpad.events import Step, Stop, answer, emit, warn
from app.services.launchpad.flow import timeout
from app.services.launchpad.follow import Follow, probe_url
from app.services.launchpad.formats import DEFAULT_REMOTE
from app.services.launchpad.git_commands import Git, GitFailed, _last_line
from app.services.launchpad.github_api import GitHub, ensure_identity
from app.services.launchpad.launchpad_cli import (
    Launchpad,
    LaunchpadFailed,
    app_ref,
    app_repo,
    app_summary,
    app_url,
    launchpad_url,
    workflow_name,
)
from app.services.launchpad.project_git import github_full, read_git


# ── watch, apps, link, unlink ────────────────────────────────────────────────

def _launchpad() -> Launchpad:
    key = os.environ.get("XO_API_KEY", "").strip()
    if not key:
        raise Stop("launchpad_key_missing")
    if not launchpad_url():
        raise Stop("launchpad_url_missing")
    lp = Launchpad(key)
    if not lp.available():
        raise Stop("launchpad_cli_missing")
    return lp


def _github() -> GitHub | None:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    return GitHub(token) if token else None


def _linked(project: Path) -> dict[str, Any]:
    config, error = read_config(project)
    if error:
        raise Stop("config_invalid", f"deploy.json is not valid: {error}")
    if not config or not config.get("app_id"):
        raise Stop("not_linked")
    return config


def watch(args: argparse.Namespace) -> None:
    project = Path(args.project).resolve()
    config = _linked(project)
    lp = _launchpad()
    try:
        status = lp.call("app", "status", config["app_id"]) or {}
    except LaunchpadFailed as exc:
        if exc.not_found:
            raise app_missing(project, config) from None
        raise exc.stop("launchpad_unreachable") from None
    app = status.get("app") or {}
    release = status.get("release") or {}
    emit("status", app=app_summary(app), release={k: release.get(k) for k in (
        "id", "number", "rollout_status", "failure", "created_at", "finished_at")} if release else None,
         live={k: (status.get("status") or {}).get(k) for k in ("state", "reason", "message", "replicas")})
    repo = config.get("repo") or {}
    follow = Follow(lp, _github(), repo.get("full_name"), repo.get("branch"))
    expect_new, before = False, app.get("current_release_id")
    with Step("build") as step:
        if follow.gh is None:
            step.skip("GitHub is not connected, so the build cannot be followed.")
        else:
            found = follow.find_run(config.get("workflow") or workflow_name(app.get("slug") or config.get("slug")),
                                    None)
            if found is None:
                step.skip("No build found on GitHub.")
            elif found.get("status") != "completed":
                follow.build(found)
                expect_new = True
                step.done("Built")
            else:
                if found.get("conclusion") != "success":
                    warn(f"The last build {found.get('conclusion')}: {found.get('html_url')}")
                step.skip(f"The last build {found.get('conclusion')}.")
    with Step("release") as step:
        status = follow.release(config["app_id"], after=before, expect_new=expect_new)
        if status is None:
            step.skip("The app has no release yet.")
        else:
            app = status.get("app") or app
            release = status.get("release") or {}
            step.done(f"Release #{release.get('number')} is live")
    with Step("url") as step:
        url = app_url(app)
        code = probe_url(url, timeout("url_seconds")) if url and status is not None else None
        step.done(f"{url} answered HTTP {code}" if code else f"{url}")
    emit("done", url=app_url(app), http_status=code,
         app=app_ref(app),
         release=(release or {}).get("number"))


def apps(args: argparse.Namespace) -> None:
    project = Path(args.project).resolve()
    config, _error = read_config(project)
    git = read_git(project)
    name = (config or {}).get("name") or slug_name(project.name)
    repos = {r for r in (((config or {}).get("repo") or {}).get("full_name"), git.get("origin_github")) if r}
    out = []
    for app in _launchpad().apps():
        summary = app_summary(app)
        match = [m for m, hit in (("name", app.get("name") == name), ("repo", summary["repo"] in repos)) if hit]
        out.append({**summary, "match": match, "linkable": app.get("source") == "github"})
    out.sort(key=lambda a: (-len(a["match"]), not a["linkable"], a.get("name") or ""))
    answer(apps=out, linked=(config or {}).get("app_id"), name=name)


def link(args: argparse.Namespace) -> None:
    project = Path(args.project).resolve()
    config, error = read_config(project)
    if error:
        raise Stop("config_invalid", f"deploy.json is not valid: {error}")
    git = read_git(project)
    if not git.get("repo"):
        raise Stop("needs_agent", "The project is not a git repository yet.")
    lp = _launchpad()
    try:
        app = (lp.call("app", "get", args.app) or {}).get("app") or {}
    except LaunchpadFailed as exc:
        if exc.not_found:
            raise Stop("app_not_found") from None
        raise exc.stop("launchpad_unreachable") from None
    if config and config.get("app_id") and config["app_id"] != app.get("id"):
        raise Stop("already_linked", data={"app_id": config["app_id"], "name": config.get("name")})
    full = app_repo(app)
    if app.get("source") != "github" or not full:
        raise Stop("not_a_github_app", data={"app": app_summary(app)})
    params = app.get("params") if isinstance(app.get("params"), dict) else {}
    branch = params.get("branch") if isinstance(params.get("branch"), str) else git.get("branch")
    remotes = git.get("remotes") or {}
    remote = next((n for n, url in sorted(remotes.items(), key=lambda kv: kv[0] != "origin")
                   if github_full(url) == full), None)
    tool = Git(project)
    if remote is None:
        remote = DEFAULT_REMOTE if DEFAULT_REMOTE not in remotes else f"{DEFAULT_REMOTE}-{app.get('slug', 'app')}"[:64]
        tool.remote_set(remote, full)
    gh = _github()
    if gh is not None:
        status, data = gh.repo(full)
        if status != 200 or not (data.get("permissions") or {}).get("push"):
            warn(f"The connected GitHub account cannot push to {full}; deploys need an account that can.")
    ensure_identity(tool, gh)
    previous = config or {}
    declared = previous.get("env") or [{"name": e["name"], "sensitive": e["sensitive"]} for e in env_names(project)]
    linked = {**previous, "schema": 1, "name": app.get("name"), "app_id": app.get("id"), "slug": app.get("slug"),
              "url": app_url(app),
              "repo": {"full_name": full, "remote": remote, "branch": branch},
              "port": app.get("port"), "health_path": app.get("health_path")}
    if declared:
        linked["env"] = declared
    write_config(project, linked)
    remember_link(project, app.get("id"), full)
    try:
        commit = tool.commit([CONFIG_NAME], f"Link Launchpad app {app.get('name')}")
    except GitFailed as exc:
        commit = None
        warn(f"deploy.json is written but not committed: {_last_line(exc.output)}")
    answer(config=ordered_config(linked), commit=commit, app=app_summary(app))


def unlink(args: argparse.Namespace) -> None:
    project = Path(args.project).resolve()
    path = project / CONFIG_NAME
    if not path.exists():
        raise Stop("not_linked")
    config, _error = read_config(project)
    was = {"app_id": (config or {}).get("app_id"), "name": (config or {}).get("name")}
    tool = Git(project)
    if args.forget or config is None:
        path.unlink()
        message = "Remove deploy.json"
    else:
        kept = {k: v for k, v in config.items() if k not in POINTER_KEYS}
        write_config(project, kept)
        message = f"Unlink Launchpad app {was['name'] or was['app_id']}"
    commit = None
    if read_git(project).get("repo") and (tool.tracked(CONFIG_NAME) or path.exists()):
        ensure_identity(tool, _github())
        try:
            commit = tool.commit([CONFIG_NAME], message)
        except GitFailed as exc:
            warn(f"deploy.json is changed but not committed: {_last_line(exc.output)}")
    remember_link(project, None, None)
    answer(unlinked=was, forgot=bool(args.forget or config is None), commit=commit)
