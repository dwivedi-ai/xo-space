"""What the integrity check watches in a session's folder, and what it leaves out."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from app.services.policy.paths import glob_match
from app.core.errors import ServiceError
from app.services.projects.metadata.xo_structure import (
    ATTACHMENTS_DIRNAME,
    TODOS,
    WORKITEMS,
    WORKTREES_DIRNAME,
    XO_DIRNAME,
)

#: The groups a watched path belongs to (§2.1), as an item shows them.
PROJECT_CONFIG, XO, GIT = "project_config", "xo", "git"
#: Core's own watched paths; the CLIs' come from their feature lists.
CORE_WATCHED = (f"{XO_DIRNAME}/**",)
#: Never watched: the thread worktrees inside ``.xo/``, and the files the
#: owner attaches (``.xo/attachments/``): data XO writes on each upload,
#: which nothing loads or runs, so watched they would only report XO's own
#: writes. Agents still can't write there (``.xo/**`` is protected).
WORKTREES_UNWATCHED = (f"{XO_DIRNAME}/{WORKTREES_DIRNAME}/**",)
ATTACHMENTS_UNWATCHED = (f"{XO_DIRNAME}/{ATTACHMENTS_DIRNAME}", f"{XO_DIRNAME}/{ATTACHMENTS_DIRNAME}/**")
NEVER_WATCHED = (*WORKTREES_UNWATCHED, *ATTACHMENTS_UNWATCHED)
#: What XO's own services rewrite in a ``.xo/`` it shares with a session:
#: a project's todos (on every change) and the work items older versions wrote, and, at the projects
#: root, the workspace's records (``space.json`` hourly; ``projects.json``,
#: ``xo.json``, ``workspace.json`` and the legacy ``inbox.json``).
XO_REWRITTEN = (TODOS, WORKITEMS, "space.json", "projects.json", "xo.json", "workspace.json", "inbox.json")
#: Left out where XO writes the session's own folder (snapshot mode): the
#: documents above and the temp siblings XO's atomic writes leave for an
#: instant (``app/core/storage/atomic_write.py``'s three namings).
SNAPSHOT_UNWATCHED = (*NEVER_WATCHED, *(f"{XO_DIRNAME}/{pattern}" for name in XO_REWRITTEN for pattern in (
    name, f"{name}.tmp", f".{name}.tmp", f".{name}.*.tmp")))
#: The names of what a worktree's check reads in the project's main checkout.
MAIN = "main:"
#: git's own files, by the names an item shows (the ``.git`` entry is shown
#: as itself: it is in the session's folder).
DOTGIT, GIT_CONFIG, GIT_WORKTREE_CONFIG, GIT_HOOKS = ".git", "git:config", "git:config.worktree", "git:hooks"
#: git's modes for what a tree entry holds.
FILE_MODE, EXEC_MODE, LINK_MODE, GITLINK_MODE = "100644", "100755", "120000", "160000"
#: An entry the walk couldn't read: its kind, its change, and the one hash
#: that stands for it (so it is reported once while it stays unreadable).
UNREADABLE_ENTRY = "unreadable"
UNREADABLE_SHA256 = hashlib.sha256(b"unreadable").hexdigest()
#: Right in a project-config pattern's folder, the files that matter most
#: (kept checked over ``MAX_ENTRIES``), and the folder all of whose files do.
PRIORITY_NAMES = ("settings*", "hooks*", "config*")
PRIORITY_FOLDER = "hooks"


class CheckFailed(ServiceError):
    """The check couldn't run (the folder is gone, git is missing, the base
    commit can't be read): reported like a change, never raised past the
    watch. ``reason`` is its code; the message says what to do."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__("integrity_check_failed", message, status=500)
        self.reason = reason


# ── what is watched ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class Watch:
    """The paths a check looks at: every agent's project config, core's
    (``.xo/**``; none in a project's main checkout, whose ``.xo/`` is XO's
    own), what is left out (``unwatched``: ``SNAPSHOT_UNWATCHED`` where XO
    writes the same folder), and the folders never watched (``skip``: the
    CLIs' homes and XO's state root, resolved)."""

    project_config: tuple[str, ...]
    skip: tuple[Path, ...] = ()
    core: tuple[str, ...] = CORE_WATCHED
    unwatched: tuple[str, ...] = NEVER_WATCHED

    @property
    def patterns(self) -> tuple[tuple[str, str], ...]:
        """(pattern, group), the CLIs' first."""
        return (*((p, PROJECT_CONFIG) for p in self.project_config), *((p, XO) for p in self.core))

    @property
    def roots(self) -> tuple[str, ...]:
        """Where a walk starts: each pattern's folders up to its first
        wildcard ("" when it starts with one: the whole folder), none inside
        another."""
        roots = sorted({_root(p) for p, _group in self.patterns})
        return tuple(r for r in roots if not any(_on_or_under(r, other) for other in roots if other != r))

    def group(self, rel: str, *, link: bool = False) -> str | None:
        """The group that watches ``rel``, or None. A link counts on the way
        to a watched path too (a symlinked folder above it)."""
        path = PurePosixPath(rel)
        if any(glob_match(path, p) for p in self.unwatched):
            return None
        for pattern, group in self.patterns:
            if glob_match(path, pattern) or (link and _on_the_way(rel, _root(pattern))):
                return group
        return None

    def descends(self, rel: str) -> bool:
        """Whether a folder can hold a watched path: on the way to or under
        a pattern's root, outside ``.git`` (git's own are read apart) and
        outside what is left out."""
        path = PurePosixPath(rel)
        if path.parts[:1] == (DOTGIT,) or any(glob_match(path, p) for p in self.unwatched):
            return False
        return any(_on_the_way(rel, _root(pattern)) for pattern, _group in self.patterns)

    def skipped(self, path: Path) -> bool:
        return any(path == s or s in path.parents for s in self.skip)

    def priority(self, rel: str) -> bool:
        """Whether ``rel`` is a project config file that matters most: one a
        pattern names exactly, or, right in a pattern's folder, a
        ``settings*``, ``hooks*`` or ``config*`` file, or anything under its
        ``hooks/``."""
        for pattern in self.project_config:
            root = _root(pattern)
            if root == pattern:
                if rel == pattern:
                    return True
            elif root and rel.startswith(root + "/"):
                inside = PurePosixPath(rel[len(root) + 1:]).parts
                if inside[0] == PRIORITY_FOLDER and len(inside) > 1 or len(inside) == 1 and any(
                        fnmatchcase(inside[0], name) for name in PRIORITY_NAMES):
                    return True
        return False

    def priority_descends(self, rel: str) -> bool:
        """Whether the priority walk opens a folder: on the way to a project
        config pattern's folder, that folder, or its ``hooks/`` and below."""
        for pattern in self.project_config:
            root = _root(pattern)
            if root and (root.startswith(rel + "/") or rel == root or rel == f"{root}/{PRIORITY_FOLDER}"
                         or rel.startswith(f"{root}/{PRIORITY_FOLDER}/")):
                return True
        return False


def _root(pattern: str) -> str:
    parts = []
    for part in PurePosixPath(pattern).parts:
        if any(c in part for c in "*?["):
            break
        parts.append(part)
    return "/".join(parts)


def _on_or_under(rel: str, root: str) -> bool:
    return root == "" or rel == root or rel.startswith(root + "/")


def _on_the_way(rel: str, root: str) -> bool:
    return _on_or_under(rel, root) or root.startswith(rel + "/")


def _join(rel: str, name: str) -> str:
    return f"{rel}/{name}" if rel else name
