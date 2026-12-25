"""``xo-space setup``: what install.sh runs from the unpacked download. Safe to run again."""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path
from typing import Callable

from command import agents, health, processes, releases, service, settings, supervisor, update
from command.places import Places, Problem, old_install, read_json, version_of, write_json, write_text

MARK = "# added by xo-space"
#: Settings of an old checkout's .env that describe where that install was, not what the person wants.
OLD_PLACES = frozenset({"XO_PROJECTS_ROOT", "QUIRQ_STATE_ROOT", "QUIRQ_PUBLIC_URL", "UVICORN_RELOAD", "STAGE"})

Say = Callable[[str], None]


def run(places: Places, unpacked: Path, args, say: Say, agree: Callable[..., bool]) -> int:
    first = not places.current.exists()
    if first and not places.pointer.exists() and not os.environ.get("QUIRQ_STATE_ROOT"):
        if old := old_install():
            places = Places(places.programs, Path(old["state_root"]))
    _check(places, args.projects)
    if unpacked.parent != places.versions:
        with processes.only_one(places.command_lock):
            now, version = places.version() if not first else None, version_of(unpacked)
            if now and version and releases.order(version) < releases.order(now):
                say(f"XO Space {now} is installed, and {version} is older. Nothing was changed. To go back: "
                    "xo-space rollback")
                return 0
            root = places.versions / releases.take(places, unpacked)
        # Go on from the final folder: the one this runs from has just moved.
        os.execv(root / "bin" / "xo-space", [str(root / "bin" / "xo-space"), "setup", "--from", str(root),
                                             *_same_options(args)])
    with processes.only_one(places.command_lock):
        if first:
            _adopt(places, say)
        new = {}
        if args.projects:
            new["projects"] = os.path.abspath(os.path.expanduser(args.projects))
        if args.no_service:
            new["service"] = False
        settings.change(places, **new)
        settings.record_shell(places)
        write_json(places.pointer, {**read_json(places.pointer), "state": str(places.state)})

        now, version = places.version() if not first else None, version_of(unpacked)
        running = bool(health.live(places))
        if now and now != version:
            done = update.switch(places, version, say)
            say(f"Updated from {now} to {version}.")
            running = done["url"] is not None
        else:
            releases.use(places, version)
        _link(places)
        path_note = _on_path(places)
        say(f"XO Space {version} is in {places.programs}")
        say(f"  your projects:       {settings.projects(places)}")
        say(f"  settings and data:   {places.state}")

        if note := settings.missing_ui(places):
            say(f"\n{note}")

        if args.no_start:
            say("Start it with: xo-space start" + path_note)
            return 0
        try:
            supervisor.refuse_older(places) if not running else None
        except Problem as exc:
            say(f"\nInstalled, but not started. {exc}")
            return 0
        if running:
            url = health.state(places)["url"]
        else:
            say("Starting …")
            url = update.begin(places, say)
    manager = service.choose(places)
    say(f"\nXO Space runs at {url}")
    if manager.at_login and settings.load(places)["start_at_login"]:
        say("It goes on when you close this window, and starts when you log in. To change that: "
            "xo-space start-at-login off")
    offer_agent(url, say, agree)
    say(f"\nStop it with: xo-space stop     Remove it with: xo-space uninstall{path_note}")
    if not args.no_open:
        from command.cli import open_page
        open_page(url)
    return 0


def _same_options(args) -> list[str]:
    options = [f"--{name.replace('_', '-')}" for name in ("no_service", "no_start", "no_open", "yes")
               if getattr(args, name)]
    return options + (["--projects", args.projects] if args.projects else [])


def _check(places: Places, projects: str | None) -> None:
    link = places.link
    if os.path.lexists(link) and not (link.is_symlink() and _ours(places, link)):
        raise Problem(f"{link} already exists and isn't from this installer. Move it away and run the installer again.")
    for one, other in ((places.state, places.programs), (places.programs, places.state)):
        if one == other or other in one.parents:
            raise Problem(f"The program ({places.programs}) and its data ({places.state}) can't be inside one another: "
                          "removing one would remove the other. Choose another XO_SPACE_HOME or QUIRQ_STATE_ROOT.")
    if projects:
        chosen = Path(os.path.abspath(os.path.expanduser(projects)))
        for own in (places.programs, places.state):
            if chosen == own or own in chosen.parents:
                raise Problem(f"The projects folder can't be inside {own}.")


def _ours(places: Places, link: Path) -> bool:
    return Path(os.path.normpath(link.parent / os.readlink(link))) == places.current / "bin" / "xo-space"


def _adopt(places: Places, say: Say) -> None:
    """Take over the settings of an install that the older install.sh made. Its files stay as they are."""
    old = old_install()
    if not old or Path(old["state_root"]) != places.state or read_json(places.settings):
        return
    say(f"Found your earlier XO Space. Its settings and data in {places.state} are used where they are.\n"
        "Don't run the earlier one's uninstall.sh: it would remove them. You can delete its folder instead"
        + (f" ({old['repo_dir']})." if old.get("repo_dir") else "."))
    found = {}
    if old.get("projects_root"):
        found["projects"] = old["projects_root"]
    if isinstance(old.get("port"), int) and old["port"] not in (settings.DEFAULT_PORT, settings.DEFAULT_PORT + 1):
        found["port"] = old["port"]             # 5003 was only ever the stand-in for a busy 5002
    settings.change(places, **found)
    env = Path(old.get("repo_dir") or "/nonexistent") / ".env"
    if env.is_file() and not places.env_file.exists():
        kept = [line for line in env.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.partition("=")[0].replace("export ", "").strip() not in OLD_PLACES]
        write_text(places.env_file, f"# Your settings, copied from {env}\n" + "\n".join(kept) + "\n")


def _link(places: Places) -> None:
    places.link.parent.mkdir(parents=True, exist_ok=True)
    if places.link.is_symlink():
        places.link.unlink()
    places.link.symlink_to(places.current / "bin" / "xo-space")


def _on_path(places: Places) -> str:
    """Make the command findable in new terminals; what to add to a hint when this one can't find it yet."""
    folder = str(places.link.parent)
    if folder in os.environ.get("PATH", "").split(os.pathsep) and folder in settings.login_path().split(os.pathsep):
        return ""
    shell = Path(os.environ.get("SHELL") or "sh").name
    mac = sys.platform == "darwin"
    file = {"zsh": ".zshrc", "bash": ".bash_profile" if mac else ".bashrc",
            "fish": ".config/fish/conf.d/xo-space.fish"}.get(shell, ".profile")
    profile = Path.home() / file
    if shell == "bash" and mac:                 # bash reads the first of these that exists, and only that one
        profile = next((p for name in (".bash_profile", ".bash_login", ".profile") if (p := Path.home() / name).exists()),
                       profile)
    made = not profile.exists()
    line = (f"fish_add_path {shlex.quote(folder)}  {MARK}" if shell == "fish"
            else f'export PATH={shlex.quote(folder)}:"$PATH"  {MARK}')
    try:
        text = profile.read_text(encoding="utf-8") if profile.exists() else ""
        if MARK not in text:
            profile.parent.mkdir(parents=True, exist_ok=True)
            with open(profile, "a", encoding="utf-8") as stream:
                stream.write(("" if not text or text.endswith("\n") else "\n") + line + "\n")
            settings.change(places, path_file_made=made)
        settings.change(places, path_file=str(profile))
    except (OSError, UnicodeError):
        return f"\nThe command is {places.link}. Its folder isn't on your PATH."
    if folder in os.environ.get("PATH", "").split(os.pathsep):
        return ""
    return f"\nOpen a new terminal to use the command, or call it as {places.link}"


def offer_agent(url: str, say: Say, agree: Callable[..., bool]) -> None:
    """Say which agent answers. With none on this machine, offer the one Space would like."""
    choice = agents.read(url).get("choice") or {}
    name = choice.get("wanted")
    if choice.get("message"):
        say(choice["message"])
    if choice.get("state") != "none_installed" or not name:
        return
    if not agree(f"Install {name} now?", default=True, unasked=False):
        say(f"Space works without one, but a chat needs an agent. Later: xo-space agent install {name}")
        return
    try:
        agents.install(url, name, lambda line: say(f"  {line}"))
        say(f"{name} is installed.")
    except Problem as exc:
        say(f"{exc}\nSpace runs all the same. Try again with: xo-space agent install {name}")
