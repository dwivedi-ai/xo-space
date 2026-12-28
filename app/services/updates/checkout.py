"""A normal install's Space: the git checkout it runs from, compared with a
branch of its own ``origin`` and moved to it.

Conservative on purpose: a checkout with local changes is never touched, a
branch only ever fast-forwards, and :func:`move_back` undoes a move. The
checkout is the person's own, so git reads their config here (a private
origin needs their credentials), but hooks and fsmonitor stay off. Every
function is synchronous: the runner and a route's thread both call them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from app.core import supervised
from app.core.errors import ServiceError
from app.core.git_safe import git_sync, parse_heads
from app.core.git_safe import status as parse_status
from app.core.commands import CommandResult

ORIGIN = "origin"
_LS_REMOTE_TIMEOUT_S = 20
_FETCH_TIMEOUT_S = 120
#: git_safe allows no transport; these commands need origin's.
_ENV = {"GIT_ALLOW_PROTOCOL": "file:git:http:https:ssh", "GIT_NO_LAZY_FETCH": "0"}
#: https://user:token@host/... -> https://host/... before a message is shown.
_USERINFO = re.compile(r"//[^/@\s]+@")


@dataclass(frozen=True)
class Plan:
    """What an update to ``target`` would do. ``latest`` is None when origin
    has no such branch; ``changed`` is empty when the checkout already holds
    it; ``local`` is the commit of the checkout's own ``target`` branch."""

    branch: str
    head: str
    target: str
    latest: str | None
    changed: tuple[str, ...]
    local: str | None
    branches: tuple[str, ...]


def why(result: CommandResult) -> str:
    """The last line a failed command printed, without credentials or its full stop."""
    if result.timed_out:
        return "it took too long"
    lines = (result.stderr or result.output).strip().splitlines()
    return _USERINFO.sub("//", lines[-1].strip())[:300].rstrip(".") if lines else "no output"


def _git(root: Path, *args: str, timeout: float = 60.0) -> CommandResult:
    # Not logged: git's errors can quote origin's URL, with a token in it.
    return git_sync(root, *args, timeout=timeout, env=_ENV, log_output=False)


def _must(root: Path, what: str, *args: str, timeout: float = 60.0) -> str:
    result = _git(root, *args, timeout=timeout)
    if not result.ok:
        raise ServiceError("git_failed", f"git couldn't {what} in {root}: {why(result)}.", status=500)
    return result.output.strip()


def _from_origin(root: Path, *args: str, timeout: float) -> str:
    result = _git(root, *args, timeout=timeout)
    if not result.ok:
        raise ServiceError("github_unreachable", f"Couldn't read from the checkout's origin ({why(result)}). "
                                                 "Check the internet connection and try again.", status=502)
    return result.output


def _contains(root: Path, commit: str, older: str) -> bool:
    """Whether ``older`` is in ``commit``'s history."""
    result = _git(root, "merge-base", "--is-ancestor", older, commit)
    if result.returncode not in (0, 1):
        raise ServiceError("git_failed", f"git couldn't compare two commits in {root}: {why(result)}.", status=500)
    return result.returncode == 0


def _where(root: Path) -> tuple[str, str]:
    """The checkout's branch and commit; a ServiceError saying what to do
    when it can't update itself."""
    if not (root / ".git").exists():
        if supervised.on():
            raise ServiceError("not_a_checkout", "This Space came as a download and isn't updated from here. "
                                                 "Run `xo-space update` in a terminal.", status=409)
        raise ServiceError("not_a_checkout", f"Space can't update itself: {root} isn't a git checkout. "
                                             "Install Space again with its installer.", status=409)
    _must(root, "open the checkout", "rev-parse", "--git-dir")
    branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    if not branch.ok:
        raise ServiceError("detached_head", f"Space can't update itself: {root} isn't on a branch (detached HEAD). "
                                            "Run `git switch main` there, then check again.", status=409)
    if ORIGIN not in _must(root, "list the remotes", "remote").split():
        raise ServiceError("no_origin", f"Space can't update itself: {root} has no '{ORIGIN}' remote. "
                                        f"Add one with `git remote add {ORIGIN} <url>`, then check again.", status=409)
    return branch.output.strip(), _must(root, "read the current commit", "rev-parse", "--verify", "HEAD^{commit}")


def plan(root: Path, target: str) -> Plan:
    """Compare the checkout with ``target`` at its origin. Reads origin, and
    fetches the branch's commit when the checkout doesn't have it; no file
    of the checkout changes."""
    branch, head = _where(root)
    heads = parse_heads(_from_origin(root, "ls-remote", "--heads", ORIGIN, timeout=_LS_REMOTE_TIMEOUT_S))
    branches = tuple(sorted(heads))
    if target not in heads:
        return Plan(branch, head, target, None, (), None, branches)
    latest = heads[target]
    if not _git(root, "cat-file", "-e", f"{latest}^{{commit}}").ok:
        # The installer clones one commit of one branch, so the branch is named in full; without
        # --depth git fetches everything since that commit, which a fast-forward needs.
        ref = f"refs/remotes/{ORIGIN}/{target}"
        _from_origin(root, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", ORIGIN,
                     f"+refs/heads/{target}:{ref}", timeout=_FETCH_TIMEOUT_S)
        latest = _must(root, "read the fetched commit", "rev-parse", "--verify", f"{ref}^{{commit}}")
    changed: tuple[str, ...] = ()
    if not _contains(root, head, latest):
        names = _must(root, "compare the files", "diff-tree", "-r", "--no-renames", "--name-only", "-z", head, latest)
        changed = tuple(name for name in names.split("\0") if name)
    local = _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{target}^{{commit}}")
    return Plan(branch, head, target, latest, changed, local.output.strip() if local.ok else None, branches)


def refuse_unsafe(root: Path, plan: Plan) -> None:
    """A ServiceError unless the checkout can be moved without losing anything."""
    if plan.latest is None:
        raise ServiceError("unknown_branch", f"xo-space has no branch {plan.target!r}.", status=422)
    dirty = parse_status(_git_status(root))
    if dirty:
        some = ", ".join(change.path for change in dirty[:3]) + (", …" if len(dirty) > 3 else "")
        raise ServiceError("local_changes", f"{root} has local changes ({some}). Commit or remove them, "
                                            "then update again.", status=409)
    if plan.changed and plan.local is not None and not _contains(root, plan.latest, plan.local):
        raise ServiceError("diverged", f"The branch {plan.target} in {root} has commits that origin's doesn't. An update "
                                       "only fast-forwards: push or rebase them, then update again.", status=409)


def _git_status(root: Path) -> str:
    result = _git(root, "status", "--porcelain=v1", "-z")
    if not result.ok:
        raise ServiceError("git_failed", f"git couldn't list the local changes in {root}: {why(result)}.", status=500)
    return result.output


def move(root: Path, plan: Plan) -> None:
    """Fast-forward to the plan's commit, switching to its branch first when
    the checkout is on another. All or nothing."""
    assert plan.latest is not None
    if plan.target != plan.branch:
        start = () if plan.local else ("--no-track", "-c")
        _must(root, f"switch to {plan.target}", "switch", "--quiet", "--no-overwrite-ignore", *start, plan.target,
              *(() if plan.local else (plan.latest,)))
        if plan.local is None:
            for key, value in (("remote", ORIGIN), ("merge", f"refs/heads/{plan.target}")):
                _git(root, "config", f"branch.{plan.target}.{key}", value)
            return
    try:
        _must(root, f"fast-forward {plan.target}", "merge", "--quiet", "--ff-only", "--no-overwrite-ignore",
              plan.latest)
    except ServiceError:
        if plan.target != plan.branch:
            _must(root, f"switch back to {plan.branch}", "switch", "--quiet", plan.branch)
        raise


def move_back(root: Path, plan: Plan) -> None:
    """Undo :func:`move`. ``--keep`` stops rather than lose an edit made since."""
    if plan.target == plan.branch:
        _must(root, "go back to the previous version", "reset", "--quiet", "--keep", plan.head)
        return
    _must(root, f"switch back to {plan.branch}", "switch", "--quiet", plan.branch)
    if plan.local is None:
        _git(root, "branch", "--quiet", "-D", plan.target)
    else:
        _git(root, "branch", "--quiet", "--force", plan.target, plan.local)
