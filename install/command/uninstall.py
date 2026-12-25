"""``xo-space uninstall``: removes the program. Projects always stay; settings and data stay unless asked."""

from __future__ import annotations

import contextlib
import os
import shutil
from pathlib import Path
from typing import Callable

from command import health, service, settings, supervisor, update
from command.places import Places, Problem, old_pointer, read_json
from command.setup import MARK, _ours


def run(places: Places, delete_data: bool, yes: bool, say: Callable[[str], None], agree: Callable[..., bool]) -> int:
    if not places.current.exists() or not places.pointer.exists():
        raise Problem("This copy of XO Space wasn't installed with the installer, so there is nothing to uninstall.")
    projects = Path(settings.projects(places)).resolve()
    if delete_data:
        _safe(places.state, projects)
    say("This removes:")
    say(f"  the program       {places.programs}")
    say(f"  the command       {places.link}")
    say("  the background service")
    if delete_data:
        say(f"  settings, sign-ins, chats and all other data in {places.state}")
    say("This stays:")
    say(f"  your projects     {projects}")
    if not delete_data:
        say(f"  settings and data {places.state}   (to remove them too: --delete-data)")
    say("  the agents' own programs")
    if delete_data and not health.live(places):
        supervisor.refuse_older(places)                 # it still works with this data
    if not yes and not agree("Remove XO Space?", default=False, unasked=False):
        raise Problem("Nothing was removed.")

    update.end(places)
    for manager in service.every(places):
        manager.remove()
    if places.link.is_symlink() and _ours(places, places.link):
        places.link.unlink()
    kept = settings.load(places)
    _clean_profile(kept.get("path_file"), kept.get("path_file_made", False))
    if delete_data:
        # Otherwise it stays: it tells the next install where the data is.
        if str(read_json(old_pointer()).get("repo_dir", "")).startswith(str(places.programs) + os.sep):
            old_pointer().unlink(missing_ok=True)
        shutil.rmtree(places.state)
    # Last, because this command runs from there. What it still needs is loaded by now.
    # Only what the installer made: XO_SPACE_HOME may name a folder with other things in it.
    for own in (places.current, places.pointer):
        own.unlink(missing_ok=True)
    for own in (places.versions, *places.programs.glob(".new.*")):
        shutil.rmtree(own, ignore_errors=True)
    for own in places.programs.glob(".current.*"):
        own.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        places.programs.rmdir()
    say("XO Space is removed.")
    return 0


def _safe(folder: Path, projects: Path) -> None:
    real = folder.resolve()
    home = Path.home().resolve()
    if real == home or real in home.parents or real == Path(real.anchor) or real == projects or real in projects.parents:
        raise Problem(f"{folder} holds more than XO Space (your home or projects folder), so it isn't removed.")


def _clean_profile(name: str | None, made: bool) -> None:
    """Take our line out again, and nothing else: bytes, because the file is the person's."""
    if not name or not (profile := Path(name)).is_file():
        return
    data = profile.read_bytes()
    left = b"".join(line for line in data.splitlines(keepends=True) if MARK.encode() not in line)
    if made and not left.strip():
        profile.unlink()
    elif left != data:
        # Written in place, not replaced: many people's profile is a link into their dotfiles. It only gets
        # shorter, so this works on a full disk too.
        with open(profile, "r+b") as stream:
            stream.write(left)
            stream.truncate()
