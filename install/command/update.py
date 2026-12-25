"""Changing the version: back up, switch, wait until healthy, and go back when it isn't.

``update.json`` is written before the switch and removed when the new version has proven itself. If the machine goes
down in between, the supervisor finds it at the next start and finishes the job either way."""

from __future__ import annotations

import shutil
import signal
import time
from pathlib import Path
from typing import Any, Callable

from command import database, health, processes, releases, service, supervisor
from command.places import Places, Problem, read_json, write_json

Say = Callable[[str], None]


def begin(places: Places, say: Say) -> str:
    """Start Space in the background and wait until it is healthy; its address. Raises with the reason and the log.

    An update that was cut off earlier is finished by this, or taken back when its version doesn't start."""
    journal = read_json(places.journal)
    if not journal:
        return _start(places, say)
    supervisor.refuse_older(places)
    resume(places)
    try:
        url = _start(places, say)
        places.journal.unlink(missing_ok=True)
        return url
    except Problem:
        if not (journal := read_json(places.journal)) or journal["from"] == places.version():
            raise
        say(f"The update to {journal['to']} was cut off and doesn't start. Going back to {journal['from']} …")
        go_back(places, journal)
        return _start(places, say)


def _start(places: Places, say: Say) -> str:
    supervisor.refuse_older(places)
    manager = service.start(places)
    why = health.wait(places, manager.still_there)
    if why is not None:
        lines = supervisor.tail(places.log, 25)
        service.stop(places)
        raise Problem(f"XO Space didn't start: {why}.\n\nThe end of {places.log}:\n"
                      + "\n".join(f"  {line}" for line in lines))
    if manager.why:
        say(f"Space runs as {manager.says}, because {manager.why}. It doesn't start by itself at login.")
    return health.state(places)["url"]


def end(places: Places) -> None:
    if not service.stop(places):
        raise Problem("XO Space is still running and couldn't be stopped. Nothing was changed.")


def switch(places: Places, to: str, say: Say, restore: Path | None = None) -> dict[str, Any]:
    """Go from the version in use to ``to``. ``restore`` is a database backup to put in place on the way.

    Returns {"version", "url"}. Raises ``Problem`` after everything is as it was."""
    before = places.version()
    if (earlier := read_json(places.journal)) and "restoring" not in earlier \
            and health.state(places)["state"] == "running":
        places.journal.unlink()                         # only its last step was cut off: it works
    elif earlier:
        raise Problem("An earlier update was cut off. Run xo-space start, which finishes it or goes back, and then "
                      "try again.")
    now = health.live(places)
    if now.get("foreground"):
        raise Problem("Space runs in a terminal or a container here (xo-space run). Stop it there first, then "
                      "update. In a container, build the image again instead.")
    was_running = bool(now or health.leftover(places))
    if was_running:
        say("Stopping Space …")
        end(places)
    supervisor.refuse_older(places)
    try:
        say("Backing up the database …")
        backup = database.back_up(places, before)
    except BaseException:
        if was_running:
            begin(places, say)
        raise
    journal = {"from": before, "to": to, "backup": str(backup), "was_running": was_running, "at": time.time()}
    write_json(places.journal, journal)
    try:
        if restore is not None:
            _restore(places, journal, restore, to)
        releases.use(places, to)
        write_json(places.journal, journal)
        say(f"Starting {to} …")
        url = _start(places, say)
        if not was_running:
            end(places)
            url = None
    except BaseException as exc:
        for kind in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(kind, lambda *_: None)        # from here on it has to finish
        why = str(exc) or type(exc).__name__
        say(f"{to} doesn't work here. Going back to {before} …")
        go_back(places, journal)
        releases.prune(places)
        write_json(places.own / "last-failed-update.json", {"version": to, "why": why, "at": time.time()})
        if was_running:
            try:
                _start(places, say)
            except Problem as second:
                raise Problem(f"{to} didn't work, and {before} is back in place but doesn't start either.\n{second}\n\n"
                              f"Why {to} didn't work: {why}") from exc
            shutil.rmtree(backup, ignore_errors=True)   # it is the database again, and that one works
        raise Problem(f"Space is back on {before}, with the database as it was. {to} didn't work: {why}") from exc
    places.journal.unlink(missing_ok=True)
    releases.prune(places)
    database.prune(places, releases.older(places))
    return {"version": to, "url": url}


def go_back(places: Places, journal: dict[str, Any]) -> None:
    """The version and the database from before the switch."""
    if not service.stop(places):
        raise Problem("The new version doesn't work and couldn't be stopped. Restart the machine: Space then goes "
                      "back by itself.")
    _undo(places, journal)


def _undo(places: Places, journal: dict[str, Any]) -> None:
    _restore(places, journal, Path(journal["backup"]), journal["from"])
    releases.use(places, journal["from"])
    places.journal.unlink(missing_ok=True)


def _restore(places: Places, journal: dict[str, Any], backup: Path, version: str) -> None:
    """Put a backup in place, noted down first: cut off in the middle, ``resume`` does it again from the start."""
    write_json(places.journal, {**journal, "restoring": str(backup), "restoring_for": version})
    database.put_back(places, backup)


def resume(places: Places) -> None:
    """Before a server starts: finish putting a backup in place if that was cut off. Without this, the wrong
    version would start on a database that is half there, and take it for its own."""
    journal = read_json(places.journal)
    if "restoring" not in journal:
        return
    backup, version = Path(journal.pop("restoring")), journal.pop("restoring_for")
    database.put_back(places, backup, again=True)
    releases.use(places, version)
    if version == journal["from"]:
        places.journal.unlink(missing_ok=True)          # it was on the way back
    else:
        write_json(places.journal, journal)


# ── called by the supervisor when no command looks after the update any more ──

def finish_alone(places: Places, version: str | None) -> None:
    journal = read_json(places.journal)             # "from": it was cut off before the switch
    if version in (journal.get("to"), journal.get("from")) and not processes.is_held(places.command_lock):
        places.journal.unlink(missing_ok=True)


def undo_alone(places: Places, say: Say) -> bool:
    journal = read_json(places.journal)
    if not journal or processes.is_held(places.command_lock):
        return False
    say(f"The update to {journal.get('to')} was cut off and doesn't start. Going back to {journal.get('from')}.")
    try:
        _undo(places, journal)
    except (Problem, OSError, KeyError) as exc:
        say(f"Going back failed: {exc}")
        return False
    return True


# ── the commands ─────────────────────────────────────────────────────────────

def check(places: Places) -> dict[str, Any]:
    release = releases.look()
    now = places.version()
    return {"version": now, "latest": release["version"],
            "available": releases.order(release["version"]) > releases.order(now or "0.0.0")}


def update(places: Places, wanted: str | None, say: Say) -> dict[str, Any]:
    _installed(places)
    release = releases.look(wanted)
    now = places.version() or "0.0.0"
    if releases.order(release["version"]) == releases.order(now):
        return {"version": now, "changed": False}
    if releases.order(release["version"]) < releases.order(now):
        if wanted:
            raise Problem(f"{release['version']} is older than the version in use, {now}. To go back: xo-space rollback")
        return {"version": now, "changed": False}       # the newest release is older: never move backwards by itself
    say(f"Downloading {release['version']} ({release['size'] / 1e6:.0f} MB) …")
    with releases.fetched(places, release) as unpacked:
        version = releases.take(places, unpacked)
    return {**switch(places, version, say), "from": now, "changed": True}


def rollback(places: Places, say: Say, agree: Callable[[str], bool]) -> dict[str, Any]:
    _installed(places)
    now, target = places.version(), releases.older(places)
    if target is None:
        raise Problem("There is no older version on this machine to go back to.")
    backup, restore = database.newest(places, target), None
    if (current := database.format_of(places.database)) is not None:
        if backup is None:
            raise Problem(f"There is no database backup from {target}, so going back could lose your work. "
                          f"Nothing was changed. The backups are in {places.backups}")
        if database.about(backup).get("format") != current:
            restore = backup
            when = time.strptime(backup.name[:15], "%Y%m%d-%H%M%S")
            if not agree(f"{now} changed the format of the database, so {target} needs the backup from "
                         f"{time.strftime('%d %B %Y, %H:%M', when)} UTC. Chats and settings made since then won't be "
                         "in it; the newer database is kept beside the backup. Go back?"):
                raise Problem("Nothing was changed.")
    return {**switch(places, target, say, restore), "from": now}


def _installed(places: Places) -> None:
    if not places.current.exists():
        raise Problem("This copy of XO Space wasn't installed with the installer, so it can't change its own version.")
