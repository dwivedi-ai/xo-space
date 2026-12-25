"""What a project's git folder says, read from its files: remotes, branches and commits. Runs no git."""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path
from typing import Any

from app.services.launchpad.flow import github_git
from app.services.launchpad.formats import FULL_RE, SHA_RE


# ── git, read from files only ────────────────────────────────────────────────

def _strip_userinfo(url: str) -> str:
    """A remote URL without credentials someone may have put in it."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if parts.scheme in ("http", "https") and "@" in parts.netloc:
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[1], parts.path, parts.query, ""))
    return url


def github_full(url: str | None) -> str | None:
    """``owner/repo`` for a GitHub remote URL (https, ssh or scp form), else None."""
    if not url:
        return None
    url = _strip_userinfo(url.strip())
    base = github_git()
    rest = None
    if url.startswith(base + "/"):
        rest = url[len(base) + 1:]
    else:
        match = (re.fullmatch(r"(?:https?|git)://(?:www\.)?github\.com/(.+)", url)
                 or re.fullmatch(r"ssh://git@(?:ssh\.)?github\.com(?::\d+)?/(.+)", url)
                 or re.fullmatch(r"git@github\.com:(.+)", url))
        rest = match.group(1) if match else None
    if rest is None:
        return None
    rest = rest.rstrip("/")
    if rest.endswith(".git"):
        rest = rest[:-4]
    return rest if FULL_RE.fullmatch(rest) else None


def _git_dirs(project: Path) -> tuple[Path, Path] | None:
    dotgit = project / ".git"
    if dotgit.is_dir():
        gitdir = dotgit
    elif dotgit.is_file():
        try:
            line = dotgit.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return None
        if not line.startswith("gitdir:"):
            return None
        gitdir = Path(line[7:].strip())
        gitdir = gitdir if gitdir.is_absolute() else (project / gitdir)
    else:
        return None
    common = gitdir
    try:
        commondir = (gitdir / "commondir").read_text(encoding="utf-8").strip()
        common = Path(commondir) if Path(commondir).is_absolute() else (gitdir / commondir)
    except (OSError, UnicodeError):
        pass
    return gitdir, common


def _read_ref(gitdir: Path, common: Path, ref: str) -> str | None:
    for base in (gitdir, common):
        try:
            value = (base / ref).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            continue
        if SHA_RE.fullmatch(value):
            return value
    try:
        for line in (common / "packed-refs").read_text(encoding="utf-8").splitlines():
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1].strip() == ref and SHA_RE.fullmatch(parts[0]):
                return parts[0]
    except (OSError, UnicodeError):
        pass
    return None


def _git_remotes(common: Path) -> dict[str, str]:
    remotes: dict[str, str] = {}
    section = None
    try:
        lines = (common / "config").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return remotes
    for raw in lines:
        line = raw.strip()
        header = re.fullmatch(r'\[\s*remote\s+"([^"]+)"\s*\]', line)
        if header:
            section = header.group(1)
            continue
        if line.startswith("["):
            section = None
            continue
        if section is not None:
            match = re.fullmatch(r"url\s*=\s*(.+)", line, re.IGNORECASE)
            if match and section not in remotes:
                remotes[section] = _strip_userinfo(match.group(1).strip().strip('"'))
    return remotes


def read_git(project: Path) -> dict[str, Any]:
    """The project's git state from its files (no command runs)."""
    dirs = _git_dirs(project)
    if dirs is None:
        return {"repo": False}
    gitdir, common = dirs
    try:
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return {"repo": False}
    branch = head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else None
    reftable = (common / "reftable").is_dir()
    if head.startswith("ref: "):
        sha = _read_ref(gitdir, common, head[5:].strip())
    else:
        sha = head if SHA_RE.fullmatch(head) else None
    remotes = _git_remotes(common)
    origin = remotes.get("origin")
    return {
        "repo": True,
        "branch": branch,
        "detached": branch is None,
        "head": sha,
        "no_commits": sha is None and not reftable and branch is not None,
        "remotes": remotes,
        "origin": origin,
        "origin_github": github_full(origin),
        "_dirs": (str(gitdir), str(common)),
    }


def own_repos(git: dict[str, Any]) -> set[str]:
    """The GitHub repos this project's own git remotes name (``owner/repo``).

    Remotes live in ``.git/config``, which a clone never copies from the
    repo it came from: they are origin and what this machine added (the
    ``launchpad`` remote an earlier deploy made, one the person added). A
    ``repo`` in deploy.json is a file the project's author wrote, so a deploy
    pushes there only when it is one of these, or when the person confirms it
    (``--use-repo``)."""
    return {full for full in map(github_full, (git.get("remotes") or {}).values()) if full}


def remote_head(git: dict[str, Any], remote: str | None, branch: str | None) -> str | None:
    """The last-fetched (or last-deployed) commit of ``remote``/``branch``."""
    if not git.get("repo") or not remote or not branch:
        return None
    gitdir, common = (Path(p) for p in git["_dirs"])
    return _read_ref(gitdir, common, f"refs/remotes/{remote}/{branch}")
