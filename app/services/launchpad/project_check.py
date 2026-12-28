"""The check: whether a project can be deployed, from its files alone. Runs no command and asks nobody."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from app.services.launchpad.deploy_json import CONFIG_NAME, read_config
from app.services.launchpad.detect import (
    detect_build,
    env_names,
    has_code,
    is_sensitive,
    repo_name_for,
    slug_name,
)
from app.services.launchpad.formats import DEFAULT_REMOTE
from app.services.launchpad.project_git import github_full, own_repos, read_git, remote_head

SUMMARIES = {
    "linked": "Linked to the Launchpad app {name}: deploying pushes {branch} and rolls out a new release.",
    "ready": "Ready to deploy as {name} on port {port}.",
    "detectable": "Deployable as {name} once you confirm the details.",
    "needs-agent": "Not deployable as it is: an agent can prepare it.",
    "not-deployable": "Nothing to deploy yet.",
}


def check(project: str | Path) -> dict[str, Any]:
    """The project's deploy state and the fields filled in for the form.
    Reads files only and runs nothing; safe to call anywhere, any time."""
    project = Path(project).expanduser()
    out: dict[str, Any] = {"schema": 1, "project": project.name, "state": "not-deployable", "summary": "",
                           "reasons": [], "blockers": [], "warnings": [], "config": None, "config_error": None,
                           "fields": {}, "build": {}, "git": {"repo": False}}
    if not project.is_dir():
        out["reasons"].append("the project folder is missing")
        out["summary"] = SUMMARIES["not-deployable"]
        return out
    config, error = read_config(project)
    git = read_git(project)
    build = detect_build(project)
    out["config"], out["config_error"] = config, error
    cfg = config or {}
    repo_cfg = cfg.get("repo") or {}

    port = cfg.get("port") or build["port"]
    port_source = "deploy.json" if cfg.get("port") else build["port_source"]
    if "health_path" in cfg:
        health, health_source = cfg["health_path"], "deploy.json"
    elif build.get("health_path"):
        health, health_source = build["health_path"], "the server code"
    else:
        health, health_source = None, "default: Launchpad checks that the port accepts connections"
    examples = {e["name"]: e for e in env_names(project)}
    declared = []
    for e in cfg.get("env") or []:
        item = {"name": e["name"], "sensitive": e.get("sensitive", is_sensitive(e["name"])), "source": CONFIG_NAME}
        if not item["sensitive"] and "default" in examples.get(e["name"], {}):
            item["default"] = examples[e["name"]]["default"]
        declared.append(item)
    known = {e["name"] for e in declared}
    detected = [e for name, e in examples.items() if name not in known]
    branch = repo_cfg.get("branch") or git.get("branch")
    remote = repo_cfg.get("remote") or (None if not repo_cfg else DEFAULT_REMOTE)
    out["fields"] = {
        "name": {"value": cfg.get("name") or slug_name(project.name),
                 "source": CONFIG_NAME if cfg.get("name") else "the project folder"},
        "port": {"value": port, "source": port_source,
                 "confident": bool(cfg.get("port")) or bool(build["port_confident"])},
        "health_path": {"value": health, "source": health_source},
        "size": {"value": cfg.get("size"),
                 "source": CONFIG_NAME if cfg.get("size") else "the template's default (preflight says which)"},
        "storage": {"value": cfg.get("storage"), "source": CONFIG_NAME if cfg.get("storage") else "none"},
        "env": declared + detected,
        "repo": {"full_name": repo_cfg.get("full_name"), "remote": remote, "branch": branch,
                 "origin": git.get("origin_github"), "new_repo_name": repo_name_for(project)},
    }
    public_build = {k: v for k, v in build.items() if not k.startswith("_")}
    out["build"] = public_build
    out["git"] = {k: v for k, v in git.items() if not k.startswith("_") and k != "remotes"}
    if git.get("repo"):
        out["git"]["remotes"] = sorted(git.get("remotes") or {})
        out["git"]["deployed_head"] = remote_head(git, remote, branch) if repo_cfg else None

    reasons, warnings, blockers = out["reasons"], out["warnings"], out["blockers"]
    if error:
        state = "needs-agent"
        reasons.append(f"deploy.json is not valid: {error}")
    elif not has_code(project):
        state = "not-deployable"
        reasons.append("the project has no code yet")
    elif cfg.get("app_id"):
        state = "linked"
        if build["dockerfile"] is None and not os.path.lexists(project / "Dockerfile"):
            warnings.append("there is no Dockerfile at the project root, so the build will fail")
    elif not git.get("repo"):
        state = "needs-agent"
        reasons.append("the project is not a git repository yet")
    elif git.get("no_commits"):
        state = "needs-agent"
        reasons.append("the repository has no commits yet")
    elif build["dockerfile"]:
        if port and (cfg.get("port") or build["port_confident"]):
            state = "ready"
        else:
            state = "detectable"
            reasons.append(f"the Dockerfile does not declare the port (EXPOSE); {port} was found in "
                           f"{build['port_source']}: confirm it" if port
                           else "the Dockerfile does not declare the port (EXPOSE): enter it")
    elif build["template"]:
        state = "detectable"
        reasons.append(f"there is no Dockerfile: a {build['template']} Dockerfile will be added")
        if not build["port_confident"]:
            reasons.append(f"port {port} is a guess ({build['port_source']}): confirm it")
    else:
        state = "needs-agent"
        reasons.extend(build.get("reasons") or ["the project's build is not clear"])
    if state in ("linked", "ready", "detectable") and git.get("repo"):
        if git.get("detached"):
            blockers.append("no branch is checked out in the project folder")
        elif repo_cfg.get("branch") and git.get("branch") != repo_cfg["branch"]:
            blockers.append(f"the app deploys {repo_cfg['branch']}, but the project folder is on {git.get('branch')}")
    if state == "linked" and not git.get("repo"):
        blockers.append("the project is not a git repository")
    recorded = repo_cfg.get("full_name")
    own = own_repos(git)
    out["fields"]["repo"]["own"] = bool(recorded) and recorded in own
    if recorded and recorded not in own:
        warnings.append(f"deploy.json names the GitHub repo {recorded}, which is not this project's origin or a "
                        "remote this machine set up: deploying asks you before pushing there"
                        + (", unless the app deploy.json links already builds it" if cfg.get("app_id") else ""))
    out["state"] = state
    out["summary"] = SUMMARIES[state].format(name=out["fields"]["name"]["value"], port=port, branch=branch)
    if state in ("linked", "ready", "detectable"):
        out["summary"] += " " + target_words(recorded, git)
    return out


def target_words(recorded: str | None, git: dict[str, Any]) -> str:
    """Where a deploy would push, in a sentence for the summary (files only:
    whether you administer origin is the preflight's to say)."""
    if recorded:
        return f"It deploys to the GitHub repo {recorded} (from deploy.json)."
    earlier = github_full((git.get("remotes") or {}).get(DEFAULT_REMOTE))
    if earlier:
        return f"It deploys to the GitHub repo {earlier} (its {DEFAULT_REMOTE} remote)."
    origin = git.get("origin_github")
    if origin:
        return f"It deploys to its origin {origin} if you administer it, else to a new private repo of yours."
    return "It deploys to a new private GitHub repo of yours."
