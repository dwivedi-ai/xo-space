"""Judges what a command does to files: reads, writes, removals, and the places it touches."""

from __future__ import annotations

import re
from pathlib import Path

from services.cowork_agent.storm.review.command_tables import (
    _CHMOD_MINUS_MODE, COPIERS, FILE_WRITERS, FIND_SAFE, FIND_VALUED, REMOVERS,
)
from services.cowork_agent.storm.review.judgement import _Judge, Tier
from services.cowork_agent.storm.review.options import Options, read_options
from services.cowork_agent.storm.review.paths import Place, Places


def _recursive(name: str, options: Options) -> bool | None:
    """Whether a reading command reads every file under its folders (with
    none named, the working folder): None when it doesn't; else whether it
    reads dot files too (``rg`` skips them unless told not to)."""
    if name == "rg":
        return options.has("--hidden", "-.") or len(options.values("-u", "--unrestricted")) >= 2
    if name in ("grep", "egrep", "fgrep"):
        recurse = options.has("-r", "-R", "--recursive", "--dereference-recursive") or "recurse" in options.values(
            "-d", "--directories")
        return True if recurse else None
    if name == "diff" and options.has("-r", "--recursive"):
        return True
    return None


def _find(judge: _Judge, args: list[str], places: Places, where: Path | None) -> None:
    """find's own grammar: start points, then an expression. Only read-only
    expression words run unasked; ``-exec``, ``-delete``, ``-fprint`` … ask."""
    judge.read_only = True
    starts, i = [], 0
    while i < len(args) and not (args[i].startswith("-") or args[i] in ("(", "!")):
        starts.append(args[i])
        i += 1
    while i < len(args):
        word = args[i]
        if word not in FIND_SAFE:
            judge.unknown("find", word)
            if word in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"):
                judge.read_only = False
        i += 2 if word in FIND_VALUED else 1
    for start in starts or ["."]:
        _read(judge, start, places, where)


def _read(judge: _Judge, path: str, places: Places, where: Path | None, *, recursive: bool = False,
          hidden: bool = True, names_only: bool = False) -> None:
    """A read of ``path``; ``recursive``: of everything under it (``hidden``:
    dot files too), so a folder holding a secret place is a secret read.
    ``names_only``: a listing (``LISTS_ONLY``), which shows names and file
    details but no contents: XO's state or a CLI's home is still asked about,
    as notable. A credentials place stays destructive even listed."""
    place = places.place(path, where)
    if place is None:
        # A variable, a glob or a brace expansion can name anything, credentials included.
        judge.secret_read = True
        judge.at_least(Tier.NOTABLE, "XO can't tell where it is, so it may be a secret", path)
    elif names_only and place in (Place.STATE_ROOT, Place.CLI_HOME):
        judge.lists_secret = True
        judge.at_least(Tier.NOTABLE, "it lists private files: names and details only, not what they hold", path)
    elif place is Place.SECRET or place is Place.STATE_ROOT or place is Place.CLI_HOME:
        judge.secret_read = True
        judge.at_least(Tier.DESTRUCTIVE, "it reads credentials or private state", path)
    elif recursive and places.holds_secret(path, where, hidden=hidden):
        judge.secret_read = True
        judge.at_least(Tier.DESTRUCTIVE, "it reads a whole folder, credentials or private state included", path)
    elif place is not Place.INSIDE:
        judge.at_least(Tier.NOTABLE, "it reads outside this session's folder", path)


def _write(judge: _Judge, path: str, places: Places, where: Path | None) -> None:
    judge.wrote = True
    if places.resolve(path, where) is None:
        _unverifiable(judge, path)
        return
    why = places.protected(path, where)
    if why:
        judge.protected.append(f"{path}: {why}")
        judge.at_least(Tier.DESTRUCTIVE, "it writes a protected path", path)
        return
    place = places.place(path, where)
    if place in _PLACE_WORDS:
        judge.at_least(Tier.DESTRUCTIVE, f"it writes {_PLACE_WORDS[place]}", path)
    elif place is Place.OUTSIDE:
        judge.at_least(Tier.NOTABLE, "it writes outside this session's folder", path)


_PLACE_WORDS = {Place.STATE_ROOT: "XO's own state", Place.OTHER_WORKTREE: "another thread's worktree",
                Place.CLI_HOME: "an agent CLI's own folder", Place.SECRET: "a credentials file",
                Place.HOME_CONFIG: "a file in your home that shells and tools load"}


def _unverifiable(judge: _Judge, path: str) -> None:
    _cannot_check(judge, "XO can't tell where it is, so it can't check it isn't protected", path)


def _cannot_check(judge: _Judge, reason: str, path: str | None = None) -> None:
    """A write XO can't place may hit a protected path, so no grant or rule
    may cover it: the person sees it every time."""
    judge.unverifiable = True
    judge.at_least(Tier.DESTRUCTIVE, reason, path)


def _guard(judge: _Judge, path: str, places: Places, where: Path | None) -> None:
    """Only the protected-path check, for a path a command may write without
    it being its main effect (a git pathspec, a file landing in a folder)."""
    if places.resolve(path, where) is None:
        _unverifiable(judge, path)
        return
    why = places.protected(path, where)
    if why:
        judge.protected.append(f"{path}: {why}")
        judge.at_least(Tier.DESTRUCTIVE, "it writes a protected path", path)


def _remove(judge: _Judge, name: str, args: list[str], places: Places, where: Path | None) -> None:
    judge.wrote = True
    spec, known = REMOVERS[name]
    options = read_options(args, spec)
    for flag in options.names() - known:
        judge.unknown(name, flag)
    targets = list(options.operands)
    if not targets:
        judge.at_least(Tier.NOTABLE, f"{name} with no visible target")
    for target in targets:
        forms = places.resolve(target, where)
        if forms is None:
            _unverifiable(judge, target)
            continue
        if any(form == places.session_folder or form in places.session_folder.parents for form in forms):
            judge.at_least(Tier.DESTRUCTIVE, f"{name} would delete this session's whole folder", target)
            continue
        why = places.protected(target, where)
        if why:
            judge.protected.append(f"{target}: {why}")
            judge.at_least(Tier.DESTRUCTIVE, "it deletes a protected path", target)
        elif places.place(target, where) is not Place.INSIDE:
            judge.at_least(Tier.DESTRUCTIVE, f"{name} outside this session's folder", target)


def _file_write(judge: _Judge, name: str, args: list[str], places: Places, where: Path | None) -> None:
    judge.wrote = True
    spec, known = FILE_WRITERS[name]
    modes = [a for a in args if name == "chmod" and _CHMOD_MINUS_MODE.match(a)][:1]
    options = read_options([a for a in args if a not in modes], spec)
    for flag in options.names() - known:
        judge.unknown(name, flag)
    operands = [*modes, *options.operands]
    into = options.value("-t", "--target-directory") if name in ("cp", "mv", "ln", "install") else None
    if name == "dd":
        targets = [a.split("=", 1)[1] for a in operands if a.startswith("of=")]
        reads = [a.split("=", 1)[1] for a in operands if a.startswith("if=")]
    elif name in COPIERS and into is not None:
        targets, reads = [into], operands
    elif name in COPIERS:
        targets, reads = operands[-1:], operands[:-1]
    elif name in ("chmod", "chown", "chgrp") and not options.has("--reference"):
        targets, reads = operands[1:], []       # the first operand is the mode or the owner
    elif name == "patch":
        # patch rewrites the file named first (or writes -o's), reading the
        # second as the patch. With no file named, or a -d folder, it writes
        # whatever files the patch itself names, which XO can't see.
        # Rejected hunks go to -r's file, and backups go where -B, -Y and -z
        # say: prefix + the file, the file's folder + prefix + its name, the
        # file + suffix.
        outputs, inputs = options.values("-o", "--output"), options.values("-i", "--input")
        if not (operands or outputs) or options.has("-d", "--directory"):
            _cannot_check(judge, "patch writes the files its patch names, which XO can't check aren't protected")
            targets, reads = [], operands + inputs
        elif outputs:
            targets, reads = outputs, operands[:2] + inputs
        else:
            targets, reads = operands[:1], operands[1:2] + inputs
        patched = operands[:1]
        targets = [*targets, *options.values("-r", "--reject-file"),
                   *(prefix + f for prefix in options.values("-B", "--prefix") for f in patched),
                   *(str(Path(f).parent / (prefix + Path(f).name))
                     for prefix in options.values("-Y", "--basename-prefix") for f in patched),
                   *(f + suffix for suffix in options.values("-z", "--suffix") for f in patched)]
    else:
        targets, reads = operands, []
    if name == "chmod" and operands and re.search(r"[ug]?\+[a-z]*s", operands[0]):
        judge.at_least(Tier.DESTRUCTIVE, "chmod +s lets a program run as its owner")
    if name == "rsync" and any(":" in a for a in operands):
        judge.at_least(Tier.DESTRUCTIVE, "rsync copies to or from another machine")
    for path in reads:
        _read(judge, path, places, where)
    for path in (*targets, *(reads if name == "mv" else ())):   # mv also removes its sources
        _write(judge, path, places, where)
    if name in COPIERS:
        # The destination may be a folder: each source lands inside it by name.
        for folder in targets:
            for source in reads:
                _guard(judge, f"{folder.rstrip('/')}/{source.rstrip('/').rsplit('/', 1)[-1]}", places, where)
    if not targets:
        judge.at_least(Tier.NOTABLE, f"{name} with no visible target")
