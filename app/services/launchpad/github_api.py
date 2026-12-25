"""What a deploy asks GitHub."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from app.services.launchpad.events import Stop
from app.services.launchpad.flow import github_api
from app.services.launchpad.formats import DEFAULT_REMOTE, USER_AGENT
from app.services.launchpad.git_commands import Git
from app.services.launchpad.project_git import github_full


def ensure_identity(git: "Git", gh: "GitHub | None", user: dict[str, Any] | None = None) -> None:
    """Commit as the git user when one is configured, else as the connected
    GitHub account (its noreply address), else as XO Space."""
    if git.run("config", "--get", "user.email", check=False).output.strip():
        return
    if user is None and gh is not None:
        try:
            status, payload, _ = gh.call("GET", "/user")
            user = payload if status == 200 and isinstance(payload, dict) else None
        except Stop:
            user = None
    login = (user or {}).get("login")
    if login:
        email = (f"{user['id']}+{login}@users.noreply.github.com" if user.get("id")
                 else f"{login}@users.noreply.github.com")
        who = str(user.get("name") or login)
    else:
        email, who = "xo-space@users.noreply.github.com", "XO Space"
    git.identity = {"GIT_AUTHOR_NAME": who, "GIT_AUTHOR_EMAIL": email,
                    "GIT_COMMITTER_NAME": who, "GIT_COMMITTER_EMAIL": email}


class GitHub:
    class _SameHost(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
                return None
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    def __init__(self, token: str) -> None:
        self.token = token
        self.opener = urllib.request.build_opener(self._SameHost())

    def call(self, method: str, path: str, body: Any = None, query: dict[str, Any] | None = None):
        """``(status, json, headers)``; raises Stop when GitHub can't be reached."""
        url = github_api() + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": USER_AGENT,
            **({"Content-Type": "application/json"} if data is not None else {})})
        try:
            with self.opener.open(request, timeout=30) as response:
                raw = response.read()
                status, headers = response.status, {k.lower(): v for k, v in response.headers.items()}
        except urllib.error.HTTPError as exc:
            raw, status, headers = exc.read(), exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}
        except (urllib.error.URLError, TimeoutError, OSError):
            raise Stop("github_unreachable") from None
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        if status == 403 and headers.get("x-ratelimit-remaining") == "0":
            raise Stop("github_unreachable", "GitHub's API rate limit is used up for now.",
                       fix="Wait a few minutes, then try again.")
        return status, payload, headers

    def repo(self, full: str) -> tuple[int, dict[str, Any]]:
        status, payload, _ = self.call("GET", f"/repos/{full}")
        return status, payload if isinstance(payload, dict) else {}

    def runs(self, full: str, **query: Any) -> list[dict[str, Any]]:
        status, payload, _ = self.call("GET", f"/repos/{full}/actions/runs", query={"per_page": 30, **query})
        return list((payload or {}).get("workflow_runs") or []) if status == 200 else []

    def run(self, full: str, run_id: int) -> dict[str, Any] | None:
        status, payload, _ = self.call("GET", f"/repos/{full}/actions/runs/{run_id}")
        return payload if status == 200 and isinstance(payload, dict) else None

    def jobs(self, full: str, run_id: int) -> list[dict[str, Any]]:
        status, payload, _ = self.call("GET", f"/repos/{full}/actions/runs/{run_id}/jobs")
        return list((payload or {}).get("jobs") or []) if status == 200 else []

    def job_log_tail(self, full: str, job_id: int, lines: int = 40) -> str | None:
        """The last lines of a job's log. GitHub answers with a redirect to
        a signed URL on another host, which is fetched without the token."""
        request = urllib.request.Request(f"{github_api()}/repos/{full}/actions/jobs/{job_id}/logs", headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": USER_AGENT})
        try:
            try:
                with self.opener.open(request, timeout=30) as response:
                    raw = response.read(4 * 1024 * 1024)
            except urllib.error.HTTPError as exc:
                location = exc.headers.get("Location") if exc.code in (301, 302, 303, 307, 308) else None
                if not location or not location.startswith("https://"):
                    return None
                signed = urllib.request.Request(location, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(signed, timeout=30) as response:
                    raw = response.read(4 * 1024 * 1024)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        text = raw.decode("utf-8", errors="replace")
        kept = [re.sub(r"^﻿?\d{4}-\d\d-\d\dT[\d:.]+Z ", "", line) for line in text.splitlines()]
        kept = [line for line in kept if line.strip()]
        return "\n".join(kept[-lines:]) or None


def own_repo(gh: GitHub, git: dict[str, Any]) -> tuple[str | None, str | None, int | None, dict[str, Any]]:
    """The repo a deploy uses when deploy.json names none: the one an earlier
    deploy made (the ``launchpad`` remote), else the origin, whichever the
    person administers. ``(repo, remote, status, data)``: no repo when neither
    is, with GitHub's answer for the last one asked about."""
    status, data = None, {}
    for remote in (DEFAULT_REMOTE, "origin"):
        full = github_full((git.get("remotes") or {}).get(remote))
        if full:
            status, data = gh.repo(full)
            if status == 200 and (data.get("permissions") or {}).get("admin"):
                return full, remote, status, data
    return None, None, status, data
