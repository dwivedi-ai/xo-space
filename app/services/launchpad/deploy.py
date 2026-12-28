"""The deploy: from the project's folder to a running app, step by step."""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from app.services.launchpad.app_commands import _github, _launchpad
from app.services.launchpad.app_links import app_missing, linked_here, remember_link, vouched_app
from app.services.launchpad.deploy_json import (
    CONFIG_NAME,
    size_name,
    size_names,
    storage_gb,
    storage_ok,
    write_config,
)
from app.services.launchpad.detect import detect_build, is_sensitive, render_template, repo_name_for
from app.services.launchpad.events import Step, Stop, emit, progress, warn
from app.services.launchpad.flow import SOURCE_WORDS, github_source, poll_seconds, repo_web_url, timeout
from app.services.launchpad.follow import Follow, probe_url
from app.services.launchpad.formats import DEFAULT_REMOTE, HEALTH_RE, NAME_RE, REPO_NAME_RE, WORKFLOW_RE
from app.services.launchpad.git_commands import Git, GitFailed, _last_line, push_refusal
from app.services.launchpad.github_api import ensure_identity, own_repo
from app.services.launchpad.launchpad_cli import (
    LaunchpadFailed,
    app_ref,
    app_repo,
    app_summary,
    app_url,
    size_label,
    workflow_name,
)
from app.services.launchpad.project_check import check
from app.services.launchpad.project_git import own_repos, read_git
from app.core.storage.atomic_write import create_file_exclusive


# ── deploy ───────────────────────────────────────────────────────────────────

class Deploy:
    def __init__(self, args: argparse.Namespace, secrets: dict[str, str]) -> None:
        self.args = args
        self.project = Path(args.project).resolve()
        self.secrets = secrets
        self.sensitive = set(args.sensitive or [])
        self.creating = False
        self.pushed = False
        self.build_sha: str | None = None
        self.before_release: str | None = None
        #: This deploy changed the app's port, health check or env, which
        #: Launchpad applies by rolling the current image out again.
        self.reapplied = False
        self.app: dict[str, Any] = {}
        self.workflow: str | None = None

    # check ──────────────────────────────────────────────────────────────
    def step_check(self) -> None:
        with Step("check") as step:
            checked = check(self.project)
            self.checked = checked
            state = checked["state"]
            if checked["config_error"]:
                raise Stop("config_invalid", f"deploy.json is not valid: {checked['config_error']}")
            if state == "not-deployable":
                raise Stop("not_deployable", data={"reasons": checked["reasons"]})
            if state == "needs-agent":
                raise Stop("needs_agent", "This project needs preparing before it can deploy: "
                                          + "; ".join(checked["reasons"]) + ".", data={"reasons": checked["reasons"]})
            git = checked["git"]
            if not git.get("repo"):
                raise Stop("needs_agent", "The project is not a git repository.")
            if git.get("detached"):
                raise Stop("detached_head")
            if git.get("no_commits"):
                raise Stop("no_commits")
            self.config = dict(checked["config"] or {})
            fields = checked["fields"]
            name = (self.args.name or self.config.get("name") or fields["name"]["value"]).strip().lower()
            if not NAME_RE.fullmatch(name):
                raise Stop("name_invalid", data={"name": name})
            port = self.args.port or self.config.get("port") or fields["port"]["value"]
            if not port:
                raise Stop("port_missing", kind="needs", options=[{"id": "port", "label": "Enter the port"}])
            if self.args.health_path is not None:
                health = self.args.health_path or None
                if health is not None and not HEALTH_RE.fullmatch(health):
                    raise Stop("config_invalid", "The health path must start with / and have no spaces.")
            else:
                health = fields["health_path"]["value"]
            branch = git["branch"]
            wanted = (self.config.get("repo") or {}).get("branch") or branch
            if branch != wanted:
                raise Stop("wrong_branch", f"This app deploys {wanted}, but the project folder is on {branch}.",
                           fix=f"Check out {wanted}, or merge your work into it, then deploy again.")
            self.name, self.port, self.health, self.branch = name, int(port), health, branch
            # The machine size and the disk: asked for now, else deploy.json's, else the template's.
            self.size = size_name(self.args.size) if self.args.size else self.config.get("size")
            if self.args.size and self.size is None:
                raise Stop("size_not_allowed", f"{self.args.size} is not a Launchpad size: "
                                               + ", ".join(size_names()) + ".", data={"size": self.args.size})
            if self.args.storage_path:
                if not storage_ok(self.args.storage_path):
                    raise Stop("config_invalid", "The disk's path must be absolute, not /, and without ..")
                self.storage = {"path": self.args.storage_path, "size_gb": self.args.storage_size or 2}
            elif self.args.storage_size:
                raise Stop("config_invalid", "A disk size needs the disk's path (storage_path).")
            else:
                self.storage = self.config.get("storage")
            # Names only: declared, detected, and the ones the owner gave values for now.
            env: dict[str, bool] = {}
            for item in fields["env"]:
                env[item["name"]] = bool(item.get("sensitive"))
            for key in self.secrets:
                env[key] = env.get(key, False) or key in self.sensitive or is_sensitive(key)
            for key in self.sensitive:
                if key in env:
                    env[key] = True
            self.env = [{"name": k, "sensitive": v} for k, v in env.items()]
            self.build = detect_build(self.project)
            self.template = self.build.get("template") if not self.build.get("dockerfile") else None
            if self.template in ("static", "node-static") and self.port != 80:
                warn(f"The generated {self.template} Dockerfile serves on port 80, so the app uses port 80, "
                     f"not {self.port}.")
                self.port = 80
            self.git = Git(self.project)
            dirty = self.git.dirty_count()
            if dirty:
                warn(f"{dirty} uncommitted change{'s' if dirty != 1 else ''} in the project folder "
                     f"{'are' if dirty != 1 else 'is'} not part of this deploy: only commits deploy.")
            step.done(f"{state}: {name} on port {self.port}, from {branch}")

    # credentials ────────────────────────────────────────────────────────
    def step_credentials(self) -> None:
        with Step("credentials") as step:
            self.lp = _launchpad()
            gh = _github()
            if gh is None:
                raise Stop("github_not_connected")
            self.gh = gh
            status, user, headers = self.gh.call("GET", "/user")
            if status in (401, 403):
                raise Stop("github_token_invalid")
            if status != 200 or not isinstance(user, dict) or not user.get("login"):
                raise Stop("github_unreachable", f"GitHub answered {status} for the signed-in user.")
            self.login = str(user["login"])
            scopes = headers.get("x-oauth-scopes")
            if scopes is not None:
                have = {s.strip() for s in scopes.split(",") if s.strip()}
                if "workflow" not in have or not ({"repo", "public_repo"} & have):
                    raise Stop("github_workflow_scope", data={"scopes": sorted(have), "source": github_source()})
            else:
                warn("GitHub does not list this token's scopes (a fine-grained token?). It needs read and write "
                     "access to Contents and Workflows, and Administration to create a repo.")
            self.git.token = gh.token
            ensure_identity(self.git, self.gh, user)
            step.done(f"Launchpad key found; GitHub connected as {self.login} "
                      f"(from {SOURCE_WORDS.get(github_source(), github_source())})")

    # repo ───────────────────────────────────────────────────────────────
    def step_repo(self) -> None:
        with Step("repo") as step:
            recorded = self.config.get("repo")
            if recorded:
                full, remote = recorded["full_name"], recorded.get("remote") or DEFAULT_REMOTE
                if not self._recorded_is_own(full) and self.args.use_repo != full:
                    origin = self.checked["git"].get("origin_github")
                    raise Stop("confirm_repo", f"deploy.json says to deploy to the GitHub repo {full}, which is "
                                               "not this project's origin or a remote this machine set up for it. "
                                               f"Push this project to {full}?",
                               kind="needs", data={"repo": full, "origin": origin},
                               options=[{"id": "use_repo", "label": f"Deploy to {full}"}])
                status, data = self.gh.repo(full)
                if status != 200:
                    raise Stop("repo_unreachable", data={"repo": full})
                if not (data.get("permissions") or {}).get("push"):
                    raise Stop("repo_no_push", data={"repo": full})
                where = self.git.remote_set(remote, full)
                if where == "added":
                    progress(f"Added the git remote {remote} for {full}")
                elif where == "elsewhere":
                    warn(f"The git remote {remote} points somewhere other than {full}; deploys push to {full}.")
                self.full, self.remote = full, remote
                step.done(f"{full} ({remote}), branch {self.branch}")
                return
            full, remote, status, _data = own_repo(self.gh, read_git(self.project))
            if full:
                self.full, self.remote = full, remote
                step.done(f"{full} ({'origin, you administer it' if remote == 'origin' else remote}), "
                          f"branch {self.branch}")
                return
            origin = self.checked["git"].get("origin_github")
            if origin:
                reason = (f"You don't administer {origin}, the project's origin" if status == 200
                          else f"{origin}, the project's origin, can't be reached with {self.login}'s GitHub account")
            elif self.checked["git"].get("origin"):
                reason = "The project's origin is not on GitHub"
            else:
                reason = "The project has no GitHub remote"
            name = self.args.repo_name or repo_name_for(self.project)
            if not REPO_NAME_RE.fullmatch(name) or name in (".", ".."):
                raise Stop("repo_name_taken", "That repo name is not valid: use letters, digits, '.', '-' and '_'.",
                           kind="needs", data={"repo_name": name})
            full = f"{self.login}/{name}"
            if not self.args.create_repo:
                raise Stop("create_repo", f"{reason}, so this project deploys from a private repo of its own: "
                                          f"create {full}?", kind="needs",
                           data={"repo": full, "reason": reason},
                           options=[{"id": "create_repo", "label": f"Create private repo {full}"},
                                    {"id": "repo_name", "label": "Use another name"}])
            status, data = self.gh.repo(full)
            if status == 200:
                if not self._reusable(full, data):
                    raise Stop("repo_name_taken", f"{full} already exists and holds other code.", kind="needs",
                               data={"repo": full, "suggestion": f"{name}-app"[:100]},
                               options=[{"id": "repo_name", "label": "Use another name"}])
                progress(f"Reusing {full}: it is empty or already holds this project's history")
            elif status == 404:
                status, made, _ = self.gh.call("POST", "/user/repos", body={
                    "name": name, "private": True, "auto_init": False, "has_wiki": False,
                    "description": f"{self.project.name}, deployed with XO Launchpad"})
                if status == 422:
                    raise Stop("repo_name_taken", f"GitHub refused the name {full}.", kind="needs",
                               data={"repo": full, "suggestion": f"{name}-app"[:100]})
                if status not in (200, 201) or not isinstance(made, dict):
                    detail = (made or {}).get("message") if isinstance(made, dict) else None
                    raise Stop("github_token_invalid" if status in (401, 403) else "github_unreachable",
                               f"GitHub could not create {full}" + (f": {detail}" if detail else f" (HTTP {status})."))
                full = made.get("full_name") or full
                progress(f"Created the private repo {full}")
            else:
                raise Stop("github_unreachable", f"GitHub answered {status} for {full}.")
            where = self.git.remote_set(DEFAULT_REMOTE, full)
            if where == "elsewhere":
                raise Stop("remote_conflict", f"This project's git remote '{DEFAULT_REMOTE}' points somewhere else.",
                           fix=f"Rename or remove the '{DEFAULT_REMOTE}' remote, then deploy again.")
            self.full, self.remote = full, DEFAULT_REMOTE
            step.done(f"{full} ({DEFAULT_REMOTE}), branch {self.branch}; origin is untouched")

    def _recorded_is_own(self, full: str) -> bool:
        """Whether deploy.json's repo is the owner's for this project without
        asking: one of the project's own git remotes, or the app and repo this
        machine itself linked or deployed this folder with (the Space's own
        record, ``links.json``, outside the project). deploy.json is the
        project author's file: a cloned one can copy the owner's app id and
        repo, but not the Space's record."""
        if full in own_repos(read_git(self.project)):
            return True
        here = linked_here(self.project)
        return bool(here) and here.get("repo") == full and here.get("app_id") == self.config.get("app_id")

    def _reusable(self, full: str, data: dict[str, Any]) -> bool:
        if not (data.get("permissions") or {}).get("admin"):
            return False
        heads = self.git.remote_heads(full)
        if not heads:
            return True
        tip = heads.get(self.branch)
        return bool(tip) and self.git.has_commit(tip) and self.git.is_ancestor(tip, "HEAD")

    # app ────────────────────────────────────────────────────────────────
    def step_app(self) -> None:
        with Step("app") as step:
            app_id = self.config.get("app_id")
            if app_id:
                try:
                    self.app = (self.lp.call("app", "get", app_id) or {}).get("app") or {}
                except LaunchpadFailed as exc:
                    if not exc.not_found:
                        raise exc.stop("launchpad_unreachable") from None
                    if not self.args.recreate:
                        raise app_missing(self.project, self.config) from None
                    self.creating = True
                    progress("The app isn't in your Launchpad account; it will be created again in it")
                if self.app:
                    if app_repo(self.app) and app_repo(self.app) != self.full:
                        warn(f"The app builds {app_repo(self.app)}, but deploy.json names {self.full}.")
                    self.before_release = self.app.get("current_release_id")
                    self.name = self.app.get("name") or self.name
                    self.workflow = self.config.get("workflow") or workflow_name(self.app.get("slug"))
                    step.done(f"{self.name}: {self.app.get('status')}, {self.app.get('public_url') or ''}".strip(", "))
                    return
            else:
                self.creating = True
            other = next((a for a in self.lp.apps() if a.get("name") == self.name), None)
            if other:
                if other.get("source") == "github" and app_repo(other) == self.full:
                    raise Stop("link_existing", f"The app {self.name} already deploys {self.full}: link it?",
                               kind="needs", data={"app": app_summary(other)},
                               options=[{"id": "link", "label": f"Link {self.name}"}])
                raise Stop("name_taken", f"Another Launchpad app is already called {self.name}.", kind="needs",
                           data={"app": app_summary(other), "suggestion": f"{self.name[:21]}-app"},
                           options=[{"id": "name", "label": "Use another name"}])
            step.done(f"A new app {self.name} will be created")

    # prepare ────────────────────────────────────────────────────────────
    def step_prepare(self) -> None:
        with Step("prepare") as step:
            paths: list[str] = []
            notes: list[str] = []
            if self.template:
                values = dict(self.build.get("_values") or {})
                text = render_template(self.template, {**values, "port": str(self.port)})
                if not create_file_exclusive(self.project / "Dockerfile", text.encode()):
                    raise Stop("not_deployable", "Dockerfile appeared while deploying; check again.")
                paths.append("Dockerfile")
                notes.append(f"added a {self.template} Dockerfile")
            if not self.creating:
                self._fixed_settings(notes)
                if self.app.get("port") != self.port:
                    self.lp.ask("app", "port", "set", self.app["id"], str(self.port))
                    notes.append(f"port set to {self.port}")
                    self.reapplied = True
                if (self.app.get("health_path") or None) != self.health:
                    self.lp.ask("app", "health", "set", self.app["id"],
                             *(["--path", self.health] if self.health else ["--tcp"]))
                    notes.append(f"health check set to {self.health or 'the port'}")
                    self.reapplied = True
                if write_config(self.project, self._config()):
                    paths.append(CONFIG_NAME)
                    notes.append("updated deploy.json")
            if paths:
                try:
                    self.git.commit(paths, "Prepare the Launchpad deploy")
                except GitFailed as exc:
                    raise Stop("commit_failed", f"Committing {', '.join(paths)} failed: {_last_line(exc.output)}") from None
                step.done("; ".join(notes).capitalize() + ", and committed it.")
            else:
                step.skip("Nothing to change.")

    def _fixed_settings(self, notes: list[str]) -> None:
        """A linked app keeps its size; its disk can only grow."""
        current = self.app.get("size")
        if self.size and current and self.size != current:
            warn(f"The app stays {size_label(current)}: Launchpad fixes the size when an app is created. "
                 f"Recreate the app to run it on {size_label(self.size)}.")
            self.size = current
        disk = self.app.get("storage") or {}
        have = storage_gb(disk.get("size"))
        if self.storage and not disk:
            warn("The app was created without a disk, and Launchpad cannot add one later; recreate the app "
                 "to give it one.")
            self.storage = None
        elif self.storage and disk:
            if self.storage.get("path") != disk.get("path"):
                warn(f"The app's disk stays at {disk.get('path')}: a disk's path cannot change.")
            wanted = self.storage.get("size_gb")
            if wanted and have and wanted > have:
                self.lp.ask("app", "storage", "resize", self.app["id"], str(wanted))
                self.app = {**self.app, "storage": {**disk, "size": f"{wanted}Gi"}}
                notes.append(f"disk grown to {wanted} GB")
            elif wanted and have and wanted < have:
                warn(f"The app's disk stays {have} GB: a disk can grow, never shrink.")
            self.storage = {"path": disk.get("path"), "size_gb": max(wanted or 0, have or 0) or have}

    def _config(self) -> dict[str, Any]:
        config = dict(self.config)
        config.update({"schema": 1, "name": self.name, "port": self.port, "health_path": self.health,
                       "repo": {"full_name": self.full, "remote": self.remote, "branch": self.branch}})
        config["size"] = self.size
        config["storage"] = self.storage
        if self.app:
            config.update({"app_id": self.app.get("id"), "slug": self.app.get("slug"),
                           "url": app_url(self.app),
                           "workflow": self.workflow or config.get("workflow")})
            if self.app.get("size"):
                config["size"] = self.app["size"]
            disk = self.app.get("storage") or None
            if disk and disk.get("path"):
                config["storage"] = {"path": disk["path"], "size_gb": storage_gb(disk.get("size"))}
        if self.env:
            config["env"] = self.env
        return {k: v for k, v in config.items() if v is not None or k == "health_path"}

    # push ───────────────────────────────────────────────────────────────
    def step_push(self) -> None:
        with Step("push") as step:
            try:
                self._push(step)
            except GitFailed as exc:
                text = exc.output
                refused = push_refusal(text)
                if refused and "workflow" in refused and "scope" in refused:
                    raise Stop("github_workflow_scope") from None
                if refused:
                    raise Stop("push_failed", f"GitHub refused the push to {self.full} {self.branch}: {refused}",
                               fix="Change what GitHub names (a branch rule or a blocked file), then deploy again."
                               ) from None
                if "rejected" in text or "non-fast-forward" in text or "fetch first" in text:
                    raise Stop("push_rejected", data={"git": _last_line(text)}) from None
                raise Stop("push_failed", f"Git failed: {_last_line(text)}") from None

    def _push(self, step: Step) -> None:
        git, full, branch = self.git, self.full, self.branch
        head = git.head()
        remote_sha = git.remote_branch(full, branch)
        if remote_sha and remote_sha != head:
            if not git.has_commit(remote_sha):
                git.fetch(full, branch, self.remote)
            if git.is_ancestor(remote_sha, head):
                pass                                    # ours is ahead: a fast-forward push
            elif git.is_ancestor(head, remote_sha):     # GitHub is ahead
                if not git.only_launchpad_files(head, remote_sha):
                    raise Stop("remote_ahead", f"{full} has commits on {branch} that this project folder lacks.")
                git.run("merge", "--ff-only", remote_sha)
                progress("Brought in Launchpad's workflow commit from GitHub")
                head = remote_sha
            else:
                base = git.out("merge-base", head, remote_sha)
                if not git.only_launchpad_files(base, remote_sha):
                    raise Stop("push_rejected", f"{full} and this project folder have both moved on {branch}.")
                git.run("merge", "--no-edit", "-m", f"Merge Launchpad's workflow from {self.remote}/{branch}",
                        remote_sha)
                progress("Merged Launchpad's workflow commit from GitHub")
                head = git.head()
        if remote_sha == head and self.args.rebuild and not self.creating:
            head = git.commit_empty("Rebuild on Launchpad")
            progress("Made an empty commit to build again")
        if remote_sha == head:
            self.build_sha = head
            git.run("update-ref", f"refs/remotes/{self.remote}/{branch}", head, check=False)
            step.skip(f"{head[:7]} is already on GitHub: nothing new to push.")
            return
        self._guard_other_apps(head)
        git.push(full, branch, self.remote)
        self.pushed, self.build_sha = True, head
        step.done(f"Pushed {head[:7]} to {full} {branch}")

    def _guard_other_apps(self, head: str) -> None:
        """Push only after the owner agreed, when the push would deploy an app
        outside their Launchpad account. GitHub runs every workflow in the
        pushed commit, and Launchpad deploys whatever image a workflow pushes,
        whoever pushed: a Launchpad workflow of someone else's app in this
        branch (a repo shared with them, or cloned from theirs) redeploys
        their app with this project's code. The answer is ``--allow-app`` with
        each app's id from ``data.apps``; it holds for this deploy only."""
        others = self._other_apps(head)
        allowed = set(self.args.allow_app or ())
        if [a for a in others if a["id"] not in allowed]:
            names = ", ".join(a["slug"] or a["workflow"] for a in others)
            many = len(others) != 1
            raise Stop("other_apps", f"Pushing to {self.full} {self.branch} would also deploy the Launchpad "
                                     f"app{'s' if many else ''} {names}, which {'are' if many else 'is'}n't in your "
                                     f"account: {'their workflows are' if many else 'its workflow is'} in this "
                                     "branch and run on every push. Push anyway?",
                       kind="needs", data={"repo": self.full, "branch": self.branch, "apps": others},
                       options=[{"id": "allow_apps", "label": "Push anyway"}])
        if others:
            warn("This push also deploys " + ", ".join(a["slug"] or a["workflow"] for a in others)
                 + ", outside your Launchpad account, as you agreed.")

    def _other_apps(self, head: str) -> list[dict[str, Any]]:
        """The Launchpad workflows in ``head`` whose app is not the owner's:
        ``{"id", "slug", "workflow"}`` each. ``slug`` is the app the file says
        it deploys, else None; ``id`` is that slug, else the file name. Own are
        this deploy's app, the app this machine itself deployed the project
        with (a deleted one being recreated) and every app in the owner's
        account; the account's list is asked for only when needed. A file
        that doesn't say its app is own only by name (``launchpad-<slug>.yml``
        of an own app, or the linked app's recorded workflow)."""
        flows = self.git.launchpad_workflows(head)
        own_slugs = {self.app.get("slug")} if self.app else set()
        own_files = {self.workflow} if self.app else set()
        if vouched_app(self.project, self.config):
            own_slugs.add(self.config.get("slug"))
            own_files.add(self.config.get("workflow") or workflow_name(self.config.get("slug")))

        def other(path: str, slug: str | None) -> bool:
            if slug:
                return slug not in own_slugs
            return os.path.basename(path) not in own_files

        left = [(path, slug) for path, slug in flows if other(path, slug)]
        if left:
            apps = self.lp.apps()
            own_slugs |= {a["slug"] for a in apps if a.get("slug")}
            own_files |= {workflow_name(a["slug"]) for a in apps if a.get("slug")}
            left = [(path, slug) for path, slug in left if other(path, slug)]
        return [{"id": slug or os.path.basename(path), "slug": slug, "workflow": os.path.basename(path)}
                for path, slug in left]

    # create ─────────────────────────────────────────────────────────────
    def step_create(self) -> None:
        with Step("create") as step:
            argv = ["app", "create", self.name, "--template", "github", "--port", str(self.port),
                    *(["--health-path", self.health] if self.health else []),
                    *(["--size", self.size] if self.size else []),
                    # xo-launchpad takes the two together or not at all.
                    *(["--storage-path", self.storage["path"], "--storage-size", str(self.storage.get("size_gb") or 2)]
                      if self.storage else []),
                    # As JSON: the CLI reads a --param value as JSON when it parses,
                    # so a branch named 2024 or true would arrive as a number or a bool.
                    "--params", json.dumps({"repoUrl": repo_web_url(self.full), "branch": self.branch}),
                    "--param-env", "githubToken=GITHUB_TOKEN"]
            self.app = self.lp.ask(*argv, failing="create_failed", extra_env={"GITHUB_TOKEN": self.gh.token},
                                   seconds=180).get("app") or {}
            if not self.app.get("id"):
                raise Stop("create_failed", "Launchpad answered without an app.")
            url = app_url(self.app)
            progress(f"Created the app {self.app.get('name')} ({size_label(self.app.get('size'))})",
                     app_id=self.app["id"], url=url, size=self.app.get("size"))
            self.before_release = None
            # Launchpad's commit (the workflow) starts the first build; bring it into the branch.
            head = self.git.head()
            deadline = time.monotonic() + timeout("workflow_commit_seconds")
            remote_sha = self.git.remote_branch(self.full, self.branch)
            while remote_sha == head and time.monotonic() < deadline:
                time.sleep(min(2.0, poll_seconds()))
                remote_sha = self.git.remote_branch(self.full, self.branch)
            self.build_sha = None
            before = [p for p in self.git.out("ls-files", "--", ".github/workflows").splitlines()
                      if WORKFLOW_RE.fullmatch(p)]
            added: list[str] = []
            if remote_sha and remote_sha != head:
                try:
                    self.git.fetch(self.full, self.branch, self.remote)
                    if self.git.is_ancestor(head, remote_sha) and self.git.only_launchpad_files(head, remote_sha):
                        added = self.git.changed(head, remote_sha)
                        self.git.run("merge", "--ff-only", remote_sha)
                        self.build_sha = remote_sha
                    else:
                        warn(f"{self.full} has other new commits on {self.branch}; pull them before the next deploy.")
                except GitFailed as exc:
                    warn(f"Could not bring in Launchpad's workflow commit: {_last_line(exc.output)}")
            else:
                warn("Launchpad's workflow commit has not reached GitHub yet; following the branch instead.")
            # The pointer, committed with [skip ci] so it does not build a second time. A
            # recreated app's old workflow would build for an app that is gone: it goes,
            # when this machine's record shows the app was the owner's. Launchpad's 404
            # is the same for someone else's app (a deploy.json that came with their
            # code), whose workflow still deploys it, so without the record it stays.
            # Any other launchpad-*.yml is another app's (one unlinked with forget
            # keeps running) and stays.
            if added:
                self.workflow = os.path.basename(added[0])
            else:
                self.workflow = workflow_name(self.app.get("slug"))
            gone = ((self.config.get("workflow") or workflow_name(self.config.get("slug")))
                    if self.args.recreate else None)
            stale = [p for p in before if gone and os.path.basename(p) == gone
                     and p not in added and os.path.basename(p) != self.workflow]
            if stale and not vouched_app(self.project, self.config):
                warn(f"{stale[0]} stays: it built the app deploy.json named, and this machine has no record "
                     "that the app was yours. Delete the file if it was.")
                stale = []
            for path in stale:
                self.git.run("rm", "-q", "--", path)
            write_config(self.project, self._config())
            try:
                committed = self.git.commit([CONFIG_NAME, *stale], f"Link Launchpad app {self.name} [skip ci]")
                if committed and self.build_sha:
                    self.git.push(self.full, self.branch, self.remote)
            except GitFailed as exc:
                warn(f"deploy.json is written but could not be committed and pushed: {_last_line(exc.output)}")
            step.done(f"{self.app.get('name')} is at {url}")

    # env ────────────────────────────────────────────────────────────────
    def step_env(self) -> None:
        with Step("env") as step:
            app_id = self.app.get("id")
            done: list[str] = []
            if self.secrets:
                argv: list[str] = ["app", "env", "set", app_id]
                extra: dict[str, str] = {}
                sensitive = {e["name"] for e in self.env if e["sensitive"]}
                for i, (key, value) in enumerate(sorted(self.secrets.items())):
                    extra[f"LAUNCHPAD_VALUE_{i}"] = value
                    argv += ["--from-env", f"{key}=LAUNCHPAD_VALUE_{i}"]
                    if key in sensitive:
                        argv += ["--sensitive", key]
                self.lp.ask(*argv, failing="env_failed", extra_env=extra)
                done = sorted(self.secrets)
                self.reapplied = True
            declared = {e["name"] for e in self.env}
            if declared:
                try:
                    present = {v.get("key") for v in (self.lp.call("app", "env", "list", app_id) or {}).get("vars") or []}
                except LaunchpadFailed:
                    present = None
                missing = sorted(declared - (present or set()) - set(done)) if present is not None else []
                if missing:
                    warn("No value on Launchpad yet for " + ", ".join(missing) + ": add them in the deploy form "
                         "if the app needs them.")
            if done:
                step.done("Set " + ", ".join(done) + " on the app")
            else:
                step.skip("No values to set.")

    # build, release, url ────────────────────────────────────────────────
    def step_build(self) -> None:
        with Step("build") as step:
            sensitive = {e["name"] for e in self.env if e["sensitive"]}
            follow = Follow(self.lp, self.gh, self.full, self.branch,
                            # A long value is hidden whatever its name (REDIS_URL carries a password);
                            # a short plain one (a port, "production") stays, or the log reads as dots.
                            hidden=[value for name, value in self.secrets.items()
                                    if name in sensitive or len(value) >= 12])
            self.follow = follow
            workflow = self.workflow or workflow_name(self.app.get("slug"))
            if self.pushed or self.creating:
                if self.reapplied and not self.creating:
                    self._release_now()
                found = follow.wait_for_run(workflow, self.build_sha)
                run_ = follow.build(found)
                self.new_build = True
                step.done(f"Built in {self._duration(run_)}" if self._duration(run_) else "Built")
                return
            self.new_build = False
            # The commit that links the app is [skip ci]: its code was built by the one
            # before it, whose build is then the branch's latest.
            found = follow.find_run(workflow, self.build_sha) or follow.find_run(workflow, None)
            if found is None:
                step.skip("No build for this commit on GitHub; showing the current release.")
                return
            if found.get("status") != "completed":
                follow.build(found)
                self.new_build = True
                step.done("Built")
                return
            built = str(found.get("head_sha") or self.build_sha or "")[:7]
            if found.get("conclusion") != "success":
                raise Stop("build_failed", f"The last build ({built}) ended with {found.get('conclusion')}, and "
                                           "nothing new was pushed.",
                           fix="Commit a fix and deploy again, or deploy with rebuild to try the same commit again.",
                           data={"run_url": found.get("html_url")})
            step.skip(f"{built} was already built.")

    def _release_now(self) -> None:
        """Take the app's release as it is now as the one to move past: the
        port, health or env change above rolled the old image out again, and
        that release must not pass for the new build's."""
        try:
            app = (self.lp.call("app", "get", self.app["id"]) or {}).get("app") or {}
        except LaunchpadFailed:
            return
        self.before_release = app.get("current_release_id") or self.before_release

    @staticmethod
    def _duration(run_: dict[str, Any]) -> str | None:
        try:
            start = datetime.fromisoformat(str(run_["run_started_at"]).replace("Z", "+00:00"))
            end = datetime.fromisoformat(str(run_["updated_at"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            return None
        seconds = max(0, int((end - start).total_seconds()))
        return f"{seconds // 60}m {seconds % 60}s" if seconds >= 60 else f"{seconds}s"

    def step_release(self) -> None:
        with Step("release") as step:
            status = self.follow.release(self.app["id"], after=self.before_release, expect_new=self.new_build)
            if status is None:
                step.skip("The app has no release yet.")
                self.release = None
                return
            self.release = status.get("release") or {}
            self.app = status.get("app") or self.app
            step.done(f"Release #{self.release.get('number')} is live")

    def step_url(self) -> None:
        with Step("url") as step:
            url = app_url(self.app)
            self.http_status = probe_url(url, timeout("url_seconds")) if url else None
            if self.http_status is None:
                warn(f"{url} did not answer yet.")
            elif self.http_status >= 400:
                warn(f"{url} answered HTTP {self.http_status}.")
            step.done(f"{url} answered HTTP {self.http_status}" if self.http_status else f"{url}")

    def run(self) -> None:
        self.step_check()
        self.step_credentials()
        self.step_repo()
        self.step_app()
        self.step_prepare()
        self.step_push()
        if self.creating:
            self.step_create()
        self.step_env()
        self.step_build()
        self.step_release()
        self.step_url()
        remember_link(self.project, self.app.get("id"), self.full)
        emit("done", url=app_url(self.app), http_status=self.http_status,
             app=app_ref(self.app),
             repo=self.full, branch=self.branch, commit=(self.build_sha or "")[:12] or None,
             release=(self.release or {}).get("number"), created=self.creating)
