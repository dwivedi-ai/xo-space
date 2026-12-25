"""``xo-space doctor``: what is right and what isn't. It changes nothing."""

from __future__ import annotations

import os
import shutil
from typing import Iterator

from command import agents, database, health, processes, releases, service, settings
from command.places import Places, Problem, read_json

GOOD, NOTE, BAD = "ok", "note", "problem"


def look(places: Places) -> Iterator[tuple[str, str, str]]:
    """(ok | note | problem, what, what to do)"""
    version = places.version()
    installed = places.current.exists()
    yield (GOOD, f"version {version}", "") if version else (BAD, "the program folder has no version", "Install again.")
    if installed:
        if os.path.lexists(places.link) and places.link.exists():
            found = shutil.which("xo-space")
            yield ((GOOD, "the command is on your PATH", "") if found else
                   (NOTE, f"{places.link.parent} isn't on your PATH", "Open a new terminal."))
        else:
            yield BAD, f"{places.link} is missing", "Run the installer again."

    if note := settings.missing_ui(places):
        yield NOTE, "the web pages are missing", note

    now = health.state(places)
    if now["state"] == "running":
        yield GOOD, f"running at {now['url']}", ""
        if now["version"] != version:
            yield BAD, f"{now['version']} still runs, but {version} is installed", "xo-space restart"
    elif now["state"] == "starting":
        yield BAD, f"not healthy; the server ended {now.get('exits', 0)} times", f"See {places.log}, or: xo-space logs"
    elif processes.is_held(places.engine_lock):
        yield BAD, "another Space, started another way, uses this state folder", "Stop it the way it was started."
    else:
        yield NOTE, "not running", "xo-space start"

    manager, kept = service.choose(places), settings.load(places)
    if manager.kind == "plain":
        yield NOTE, f"it runs as a background process, because {manager.why}", "It doesn't start at login."
    elif not manager.installed():
        yield NOTE, "the background service isn't set up yet", "xo-space start"
    else:
        on = manager.enabled()
        wanted = kept["start_at_login"]
        yield ((GOOD, f"{manager.says}, {'starts' if on else 'does not start'} at login", "") if on == wanted else
               (BAD, "the service doesn't match your choice for starting at login",
                f"xo-space start-at-login {'on' if wanted else 'off'}"))
    if kept.get("stops_at_logout") and manager.kind == "systemd":
        yield NOTE, "Space stops when you log out of this machine", 'sudo loginctl enable-linger "$USER"'

    missing = [p for p in settings.login_path().split(os.pathsep)
               if p and os.path.isdir(p) and p not in kept["path"].split(os.pathsep)]
    if missing:
        yield (NOTE, f"your PATH has folders the background service doesn't know: {', '.join(missing)}",
               "xo-space restart takes them over.")

    try:
        number = database.format_of(places.database)
        yield GOOD, f"database: {'none yet' if number is None else f'opens, format {number}'}", ""
    except Problem as exc:
        yield BAD, str(exc), "Stop Space, then look at the backups in " + str(places.backups)
    if read_json(places.journal) and not processes.is_held(places.command_lock):
        yield NOTE, "an update was cut off", "xo-space start finishes it or goes back."
    if failed := read_json(places.own / "last-failed-update.json"):
        if version and releases.order(str(failed.get("version"))) > releases.order(version):
            yield NOTE, f"the last update, to {failed.get('version')}, didn't work and was taken back", \
                f"The reason is in {places.own / 'last-failed-update.json'}"

    for folder in {places.programs, places.state}:
        if folder.exists() and (free := shutil.disk_usage(folder).free) < releases.ROOM_BYTES:
            yield NOTE, f"only {free // 2**20} MB free for {folder}", "An update needs about 700 MB."

    if now["state"] == "running":
        answer = agents.read(now["url"])
        choice = answer.get("choice") or {}
        for name, word, answers in agents.rows(answer):
            if word != "not installed":
                yield GOOD if word == "ready" else NOTE, f"agent {name}: {word}{', answers here' if answers else ''}", ""
        if choice.get("message"):
            yield NOTE, choice["message"], (f"xo-space agent install {choice.get('wanted')}"
                                            if choice.get("state") == "none_installed" else "")
