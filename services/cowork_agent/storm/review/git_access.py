"""Judges git and gh commands."""

from __future__ import annotations

from pathlib import Path

from services.cowork_agent.storm.review.command_tables import (
    GH_READ, GH_SPEC, GIT_FORCE, GIT_GLOBAL_REDIRECTS, GIT_GLOBAL_SAFE, GIT_GLOBAL_VALUED, GIT_KNOWN_LONG,
    GIT_LOCAL_FLAGS, GIT_OUTPUT, GIT_READ_FLAGS, GIT_READ_SUBCOMMANDS, GIT_SPEC, _PATHSPEC_SHORT,
    THREAD_BRANCH,
)
from services.cowork_agent.storm.review.file_access import _cannot_check, _guard, _read, _unverifiable, _write
from services.cowork_agent.storm.review.judgement import GIT_LOCAL, GIT_READ, _Judge, Tier
from services.cowork_agent.storm.review.options import Options, read_options
from services.cowork_agent.storm.review.paths import Place, Places


# ── git, gh ──────────────────────────────────────────────────────────────────

def _git(judge: _Judge, args: list[str], places: Places, where: Path | None, branch: str | None) -> None:
    here = where
    while args and args[0].startswith("-"):
        name, eq, value = args.pop(0).partition("=")
        if name in GIT_GLOBAL_VALUED and not eq:
            value = args.pop(0) if args else ""
        if name in GIT_GLOBAL_REDIRECTS:
            _cannot_check(judge, f"git {name} changes what git runs or where it writes, which XO can't follow")
        elif name == "-C":
            forms = places.resolve(value, here)
            here = forms[1] if forms else None
        elif name not in GIT_GLOBAL_SAFE:
            judge.unknown("git", name)
    if not args:
        judge.read_only = True
        return
    sub, options = args[0], read_options(args[1:], GIT_SPEC)
    outside = here is None or places.place(str(here), None) is not Place.INSIDE and here != places.session_folder
    if sub in GIT_READ_SUBCOMMANDS or sub == "add":
        # A path operand is read (or staged) like any other read; revisions
        # and rev:path forms name the repository's own content.
        for operand in options.operands:
            if ":" not in operand and ("/" in operand or operand.startswith(("~", "."))):
                _read(judge, operand, places, here)
    for output in options.values(*GIT_OUTPUT.get(sub, ("--output",))):
        judge.at_least(Tier.NOTABLE, f"git {sub} writes a file")
        _write(judge, output, places, here)
    if options.has("--pathspec-from-file"):
        _unverifiable(judge, "the paths listed in --pathspec-from-file")
    if sub in GIT_READ_SUBCOMMANDS or (sub in ("branch", "tag") and _lists_only(options)) or (
            sub == "remote" and (not options.operands or options.operands[0] in ("show", "get-url"))
            and options.names() <= {"-v", "--verbose"}) or (
            sub == "config" and options.has("--get", "--get-all", "--list", "-l", "--get-regexp")) or (
            sub in ("stash", "worktree") and options.operands[:1] == ("list",)) or (
            sub == "stash" and options.operands[:1] == ("show",)):
        _git_read(judge, sub, options, outside)
        return
    for flag in options.names():
        if flag.startswith("--") and flag not in GIT_KNOWN_LONG:
            judge.unknown(f"git {sub}", flag)     # git also takes prefixes: --outp is --output
    if sub == "bundle" and options.operands[:1] == ("create",) and len(options.operands) > 1:
        _write(judge, options.operands[1], places, here)
    if outside:
        judge.at_least(Tier.NOTABLE, f"git {sub} outside this session's folder")
    if sub == "push":
        return _git_push(judge, options, branch)
    if sub == "config":
        judge.protected.append("git config: it writes git's own config, which can run code")
        judge.at_least(Tier.DESTRUCTIVE, "git config changes git's own settings")
        return
    if sub == "reset" and options.has("--hard"):
        judge.at_least(Tier.DESTRUCTIVE, "git reset --hard throws away work")
        return
    if sub in ("filter-branch", "filter-repo", "update-ref", "replace"):
        judge.at_least(Tier.DESTRUCTIVE, f"git {sub} rewrites history")
        return
    if sub == "clean" and outside:
        judge.at_least(Tier.DESTRUCTIVE, "git clean outside this session's folder")
        return
    if sub in ("checkout", "restore", "rm", "mv"):
        # Any operand may be a pathspec, with "--" or without (git checkout
        # HEAD .xo/project.json), magic included (":(top)…", ":/…"); a branch
        # name never matches a protected path, so checking every operand
        # costs nothing.
        top = places.worktree or places.session_folder
        for operand in options.operands:
            path = _pathspec(operand, here, top)
            if path is not None:
                _guard(judge, path, places, here)
    if sub in ("add", "commit", "checkout", "switch", "restore", "stash", "mv", "rm", "branch"):
        if not outside and not judge.protected and _is_git_local(sub, options):
            judge.category = GIT_LOCAL
        return
    judge.at_least(Tier.NOTABLE, f"git {sub} needs a look")


def _git_read(judge: _Judge, sub: str, options: Options, outside: bool) -> None:
    judge.read_only = True
    for flag in options.names() - GIT_READ_FLAGS:
        judge.unknown(f"git {sub}", flag)
    if outside:
        judge.at_least(Tier.NOTABLE, "it reads a repository outside this session's folder")
    else:
        judge.category = GIT_READ


def _is_git_local(sub: str, options: Options) -> bool:
    """The local git work XO's default rule covers: ``git add``, ``git
    commit``, and creating a branch (``checkout -b NAME [START]``,
    ``switch -c``), each with allowlisted flags only."""
    allowed = GIT_LOCAL_FLAGS.get(sub)
    if allowed is None or not options.names() <= allowed:
        return False
    if sub in ("checkout", "switch"):
        creates = options.has("-b") if sub == "checkout" else options.has("-c", "--create")
        return creates and len(options.operands) <= 1
    return True


def _pathspec(spec: str, here: Path | None, top: Path) -> str | None:
    """The file a git pathspec names, read the way git reads it: ``:/x`` and
    ``:(top)x`` from the top of the work tree, exclusions (``:!x``,
    ``:(exclude)x``) touch nothing (None), and a pattern (git's default
    globbing, ``:(glob)``, ``:(icase)``) is returned as-is to count as
    unplaceable."""
    if not spec.startswith(":") or spec == ":":
        return spec
    if spec.startswith(":("):
        close = spec.find(")")
        if close < 0:
            return "*"                          # malformed magic: unplaceable
        magic, rest = set(spec[2:close].split(",")), spec[close + 1:]
    else:
        magic, rest = set(), spec[1:]
        while rest[:1] in _PATHSPEC_SHORT:
            magic.add(_PATHSPEC_SHORT[rest[0]])
            rest = rest[1:]
    if "exclude" in magic:
        return None
    if magic - {"top", "literal"}:
        return "*"                              # glob, icase, attr…: unplaceable
    base = top if "top" in magic else here
    return str(base / rest) if base is not None else "*"


def _lists_only(options: Options) -> bool:
    listing = {"-a", "--all", "-r", "--remotes", "-v", "-l", "--list", "--show-current", "--merged",
               "--no-merged", "--contains", "--sort", "--format", "--color", "--no-color", "--points-at"}
    return options.names() <= listing and not (options.operands and not options.has("-l", "--list"))


def _git_push(judge: _Judge, options: Options, branch: str | None) -> None:
    refs = list(options.operands[1:])         # after the remote
    if options.names() & GIT_FORCE or options.has("--tags") or any(r.startswith((":", "+")) for r in refs):
        judge.at_least(Tier.DESTRUCTIVE, "git push that forces, deletes or pushes tags")
        return
    destinations = [r.split(":", 1)[-1] for r in refs] or ([branch] if branch else [])
    if destinations and all(THREAD_BRANCH.match(d or "") for d in destinations):
        judge.at_least(Tier.NOTABLE, "git push to this thread's own branch")
    else:
        judge.at_least(Tier.DESTRUCTIVE, "git push to a shared branch")


def _gh(judge: _Judge, args: list[str]) -> None:
    options = read_options(args, GH_SPEC)
    group, action = (list(options.operands) + ["", ""])[:2]
    if group == "api":
        method = options.value("-X", "--method") or "GET"
        # Fields make gh api send a POST unless a method says otherwise.
        if method.upper() != "GET" or options.has("-f", "-F", "--field", "--raw-field", "--input"):
            judge.at_least(Tier.DESTRUCTIVE, "gh api writes to GitHub")
        else:
            judge.read_only = True
        return
    if action in GH_READ.get(group, ()):
        judge.read_only = True
        return
    if (group, action) == ("pr", "create"):
        judge.at_least(Tier.NOTABLE, "gh pr create opens a pull request")
        return
    judge.at_least(Tier.DESTRUCTIVE, f"gh {group} {action} changes GitHub".rstrip())
