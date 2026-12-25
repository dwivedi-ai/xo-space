"""Whether a file change is a session's own edit: inside its folder, and to
nothing protected. A runtime whose CLI asks about every change accepts these
itself in ``accept_edits`` and sends the rest to the host.

``project_config`` is the files in a checkout that make the runtime's own CLI
run code (its ``PROJECT_CONFIG_PATHS``)."""

from __future__ import annotations

import fnmatch
import os
from typing import Iterable

from app.agents.shared.registry.manifests import all_agents

#: Paths in a session's folder no edit is accepted for without the host: XO's
#: own state and git's (a hook there runs code); every agent's project config
#: is added from the agent manifests (``protected_paths``), as core's policy
#: does: a thread of one agent that writes another's hooks would arm it.
CORE_PROTECTED = (".xo/**", ".git/**")


def real(path: str, cwd: str) -> str:
    return os.path.realpath(path if os.path.isabs(path) else os.path.join(cwd, path))


def protected_paths(project_config: Iterable[str]) -> tuple[str, ...]:
    """XO's and git's, and every installed agent's project config as its
    manifest declares it (``project_config_paths``), the runtime's own included."""
    declared = {glob for manifest in all_agents() for glob in manifest.project_config_paths}
    return tuple(sorted({*CORE_PROTECTED, *project_config, *declared}))


def protected(path: str, cwd: str, project_config: Iterable[str]) -> str | None:
    """The protected pattern ``path`` falls under, inside ``cwd``; None for
    an ordinary file. Matched on the path as given and as it resolves, so a
    link can't hide one. Blocking (resolves links)."""
    root = os.path.realpath(cwd)
    patterns = protected_paths(project_config)
    for form in (os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd, path)), real(path, cwd)):
        for base in {os.path.normpath(cwd), root}:
            try:
                rel = os.path.relpath(form, base)
            except ValueError:
                continue
            if rel == os.curdir or rel.startswith(os.pardir):
                continue
            if os.path.basename(rel) == "config.worktree":
                return "config.worktree"
            for pattern in patterns:
                folder = pattern[:-3] if pattern.endswith("/**") else pattern
                if rel == folder or rel.startswith(folder + os.sep) or fnmatch.fnmatchcase(rel, pattern):
                    return pattern
    return None


def inside(path: str, cwd: str) -> bool:
    """Whether ``path`` resolves into ``cwd`` (links followed). Blocking."""
    root = os.path.realpath(cwd)
    found = real(path, cwd)
    return found == root or found.startswith(root.rstrip(os.sep) + os.sep)


def own_edit(paths: Iterable[str], cwd: str, project_config: Iterable[str]) -> bool:
    """A file change the runtime accepts itself: every path in it inside the
    session's folder, none protected. Blocking."""
    paths = list(paths)
    return bool(paths) and all(inside(p, cwd) and protected(p, cwd, project_config) is None for p in paths)
