"""Git history of one file inside a project, for the previewer.

The previewer shows what a file said at one commit (``git show``), and the
version list (app/services/projects/files/at_commit.py) finds the repository through the
same checks. These helpers never write to the repository.

Path validation is delegated to ``project_layout.read_project_file``
(called with ``max_bytes=0``), so the address space stays exactly the
one every other project endpoint enforces: project id plus a
project-relative path, resolved inside the project root. On top of
that, the *repository* the history is read from must itself live inside
the project: a project folder that is not a repo, sitting inside some
larger checkout, must not leak the outer repository's history into the
UI — that history was never part of the project's address space.

git runs through ``app.core.git_safe`` like every XO git command: an agent
can write a repository's config, and reading a file's history must never
run what it says.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.core.paths.project_layout import project_dir, read_project_file
from app.core.git_safe import git_sync
from app.core.commands import CommandResult

GIT_TIMEOUT_SECONDS = 10
# One version's content — same ceiling as the live file preview
# (PREVIEW_MAX_BYTES in the BFF).
VERSION_MAX_CHARS = 256 * 1024
_COMMIT_RE = re.compile(r"[0-9a-fA-F]{4,40}")


def _git(args: list[str], cwd: Path, ceiling: Path | None = None) -> CommandResult | None:
    """Run git (hooks, fsmonitor and transports off: ``app.core.git_safe``),
    or return ``None`` when git itself is unavailable."""
    res = git_sync(cwd, *args, timeout=GIT_TIMEOUT_SECONDS, log_output=False, ceiling=ceiling)
    if res.binary_missing or res.timed_out or res.exception is not None:
        return None
    return res


def owning_repository(file_dir: Path, project_root: Path) -> Path | None:
    """The top of the git repository that owns ``file_dir``, if it lies
    inside the project (a thread worktree's, a nested repository's, or the
    project's own); None otherwise. Read only, hardened git."""
    return _repo_toplevel(file_dir, project_root)


def _repo_toplevel(file_dir: Path, project_root: Path) -> Path | None:
    """The repo root owning ``file_dir``, iff it is inside the project."""
    # The file can sit folders deep: git looks up to the project, not just
    # to file_dir's parent (git_safe's default ceiling).
    proc = _git(["rev-parse", "--show-toplevel"], cwd=file_dir, ceiling=project_root.parent)
    if proc is None or proc.returncode != 0:
        return None
    toplevel = Path(proc.stdout.strip())
    try:
        toplevel.resolve().relative_to(project_root)
    except ValueError:
        return None
    return toplevel


def _locate_repo_file(name: str, relative_path: str) -> dict | None:
    """Resolve a project file and the repository owning it, if any.

    Validation is delegated to ``read_project_file`` (see the module
    docstring); ``toplevel`` and ``in_repo`` are ``None`` when no
    repository inside the project owns the file.
    """
    meta = read_project_file(name, relative_path, max_bytes=0)
    if meta is None:
        return None
    project_id = meta["project_id"]
    rel = meta["relative_path"]
    root = project_dir(project_id).resolve()
    target = root / rel
    toplevel = _repo_toplevel(target.parent, root)
    in_repo = (
        target.resolve().relative_to(toplevel.resolve()).as_posix()
        if toplevel is not None
        else None
    )
    return {
        "project_id": project_id,
        "rel": rel,
        "toplevel": toplevel,
        "in_repo": in_repo,
    }


def safe_repo_path(value: str) -> str:
    """A path inside a repository handed back by a client (see
    :func:`_safe_repo_pathspec`); ``ValueError`` when it isn't safe."""
    return _safe_repo_pathspec(value)


def _safe_repo_pathspec(value: str) -> str:
    """A historical path handed back by a client, made safe for git.

    It came from a version list this server sent, but by the time it
    returns it is client input: it must stay a relative, option-free,
    traversal-free path. It is only ever used as a pathspec *inside* the
    repository, so the blast radius of a novel bypass is showing a diff
    of some other file in the same repo — content the same client can
    already read — but there is no reason to accept garbage.
    """
    if (
        not value
        or "\x00" in value
        or value.startswith(("/", "\\", "-"))
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        raise ValueError("commit_path is not a safe repository path")
    return value


def read_file_at_commit(
    name: str,
    relative_path: str,
    commit: str,
    *,
    commit_path: str | None = None,
    max_chars: int = VERSION_MAX_CHARS,
) -> dict | None:
    """One version of a project file: its content at one commit.

    ``relative_path`` is the file as it exists *today* — it anchors
    validation and repo discovery. ``commit_path`` is the file's name at
    that commit (the ``path`` of its entry in the version list), which
    differs from today's name across renames; without it, ``git show``
    would be asked about a path the old commit never knew.

    Returns ``None`` when the project or the file does not exist, and
    raises ``ValueError`` for an unsafe path or a malformed commit.
    ``content`` is ``None`` when the version cannot be produced — no
    repository owns the file, the commit is unknown, or the path was not
    in that commit's tree — and the ``is_repo`` flag says which of those
    it was.
    """
    if not _COMMIT_RE.fullmatch(commit or ""):
        raise ValueError("commit must be an abbreviated or full hex hash")
    located = _locate_repo_file(name, relative_path)
    if located is None:
        return None

    pathspec = (
        _safe_repo_pathspec(commit_path)
        if commit_path is not None
        else located["in_repo"]
    )
    result = {
        "project_id": located["project_id"],
        "relative_path": located["rel"],
        "commit": commit,
        "name": (pathspec or located["rel"]).rsplit("/", 1)[-1],
        "is_repo": False,
        "content": None,
        "truncated": False,
    }
    toplevel = located["toplevel"]
    if toplevel is None:
        return result
    result["is_repo"] = True

    proc = _git(["show", f"{commit}:{pathspec}"], cwd=toplevel)
    if proc is None or proc.returncode != 0:
        return result
    content = proc.stdout
    if len(content) > max_chars:
        content = content[:max_chars]
        result["truncated"] = True
    result["content"] = content
    return result

