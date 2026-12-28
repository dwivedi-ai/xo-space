"""Running commands without this process's credentials, and the git commands a deploy needs."""

from __future__ import annotations

import base64
import os
import re
import urllib.parse
from pathlib import Path
from typing import Any

from app.services.launchpad.flow import github_git, repo_git_url, timeout
from app.services.launchpad.formats import WORKFLOW_RE, workflow_slug
from app.services.launchpad.project_git import github_full
from app.core.commands import run_sync

# ── commands ─────────────────────────────────────────────────────────────────

_NEVER_PASS = ("XO_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT", "LAUNCHPAD_SECRETS")


def base_env() -> dict[str, str]:
    """This process's environment minus credentials and git config overrides."""
    return {k: v for k, v in os.environ.items()
            if k not in _NEVER_PASS and not k.startswith(("GIT_CONFIG_", "LAUNCHPAD_VALUE_"))}


def run(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None,
        seconds: float | None = None, quiet: bool = False):
    return run_sync(argv, cwd=cwd, env=env, timeout=seconds or timeout("command_seconds"), separate_stderr=True,
                    log_output=not quiet, log_label="launchpad")


def _last_line(text: str, limit: int = 400) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return (lines[-1] if lines else "")[:limit]


class GitFailed(Exception):
    def __init__(self, args: tuple[str, ...], output: str) -> None:
        self.args_, self.output = args, output
        super().__init__(f"git {args[0] if args else ''} failed: {_last_line(output)}")


def push_refusal(output: str) -> str | None:
    """Why GitHub itself refused a push (a branch rule, a blocked secret, a
    missing scope), in its words; None when git failed for another reason."""
    refused = re.search(r"! \[remote rejected\][^\n]*?(?:\(([^\n]*)\))?\s*$", output, re.MULTILINE)
    if refused is None:
        return None
    said = [line.split("error:", 1)[1].strip() for line in output.splitlines()
            if line.startswith("remote:") and "error:" in line]
    return " ".join(said)[:400] or refused.group(1) or "GitHub gave no reason"


#: Every git command runs with the repository's hooks and fsmonitor off (as
#: XO's own git does, app/core/git_safe.py): a hook or an fsmonitor command is
#: code an agent may have written into the project, and a push carries the
#: GitHub token in its environment. ``--no-verify`` alone leaves pre-push,
#: post-commit and post-merge running.
GIT_SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


class Git:
    def __init__(self, project: Path, token: str | None = None) -> None:
        self.project, self.token = project, token
        self.identity: dict[str, str] = {}

    def env(self, network: bool) -> dict[str, str]:
        env = {**base_env(), "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", **self.identity}
        if network:
            # Only the transport the script pushes and fetches with
            # (https; file in tests), whatever the repository's config says.
            env["GIT_ALLOW_PROTOCOL"] = urllib.parse.urlsplit(github_git()).scheme or "https"
        if network and self.token:
            basic = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
            env.update({"GIT_CONFIG_COUNT": "2",
                        "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
                        "GIT_CONFIG_KEY_1": f"http.{github_git()}/.extraheader",
                        "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {basic}"})
        return env

    def run(self, *args: str, network: bool = False, check: bool = True, seconds: float | None = None):
        result = run(["git", *GIT_SAFE, "-C", str(self.project), *args], env=self.env(network), seconds=seconds)
        if check and not result.ok:
            raise GitFailed(args, (result.stderr or "") + (result.output or ""))
        return result

    def out(self, *args: str, **kw: Any) -> str:
        return self.run(*args, **kw).output.strip()

    def head(self) -> str:
        return self.out("rev-parse", "HEAD")

    def has_commit(self, sha: str) -> bool:
        return self.run("cat-file", "-e", f"{sha}^{{commit}}", check=False).ok

    def is_ancestor(self, older: str, newer: str) -> bool:
        return self.run("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    def remote_heads(self, full: str, branch: str | None = None) -> dict[str, str]:
        """``{branch: commit}`` on GitHub: every branch, or only ``branch``."""
        out = self.out("ls-remote", "--heads", repo_git_url(full), *([f"refs/heads/{branch}"] if branch else []),
                       network=True)
        pairs = (line.split("\t", 1) for line in out.splitlines() if "\t" in line)
        return {ref.strip().removeprefix("refs/heads/"): sha for sha, ref in pairs}

    def remote_branch(self, full: str, branch: str) -> str | None:
        return self.remote_heads(full, branch).get(branch)

    def fetch(self, full: str, branch: str, remote: str) -> None:
        self.run("fetch", "--no-tags", repo_git_url(full), f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
                 network=True, seconds=timeout("push_seconds"))

    def push(self, full: str, branch: str, remote: str) -> None:
        self.run("push", repo_git_url(full), f"HEAD:refs/heads/{branch}", network=True,
                 seconds=timeout("push_seconds"))
        self.run("update-ref", f"refs/remotes/{remote}/{branch}", "HEAD", check=False)

    def changed(self, base: str, tip: str) -> list[str]:
        return [p for p in self.out("diff", "--name-only", base, tip).splitlines() if p]

    def launchpad_workflows(self, rev: str) -> list[tuple[str, str | None]]:
        """``(path, app slug or None)`` for each Launchpad workflow in ``rev``'s tree:
        the workflows GitHub runs when ``rev`` is pushed."""
        found: list[tuple[str, str | None]] = []
        for path in self.out("ls-tree", "-r", "--name-only", rev, "--", ".github/workflows").splitlines():
            if WORKFLOW_RE.fullmatch(path):
                shown = self.run("show", f"{rev}:{path}", check=False)
                found.append((path, workflow_slug(shown.output if shown.ok else None)))
        return found

    def only_launchpad_files(self, base: str, tip: str) -> bool:
        paths = self.changed(base, tip)
        return bool(paths) and all(WORKFLOW_RE.fullmatch(p) for p in paths)

    def tracked(self, path: str) -> bool:
        return self.run("ls-files", "--error-unmatch", "--", path, check=False).ok

    def dirty_count(self) -> int:
        out = self.out("status", "--porcelain", "--untracked-files=no", check=False)
        return len([line for line in out.splitlines() if line.strip()])

    def commit(self, paths: list[str], message: str) -> str | None:
        """Commit only ``paths`` (whatever else is staged stays staged). None
        when they hold no change."""
        present = [p for p in paths if (self.project / p).exists()]
        gone = [p for p in paths if p not in present]
        if present:
            self.run("add", "-A", "-f", "--", *present)
        if gone:
            self.run("rm", "-q", "--cached", "--ignore-unmatch", "--", *gone)
        if self.run("diff", "--cached", "--quiet", "--", *paths, check=False).returncode == 0:
            return None
        self.run("commit", "--no-verify", "-m", message, "--", *paths)
        return self.head()

    def commit_empty(self, message: str) -> str:
        self.run("commit", "--no-verify", "--allow-empty", "--only", "-m", message)
        return self.head()

    def remote_set(self, name: str, full: str) -> str:
        """Make ``name`` point at ``full``: "added", "same" or "elsewhere"."""
        current = self.run("remote", "get-url", name, check=False)
        if not current.ok:
            self.run("remote", "add", name, repo_git_url(full))
            return "added"
        return "same" if github_full(current.output.strip()) == full else "elsewhere"
