"""The words a person types, and what they see. Exit codes: 0 fine, 1 failed, 2 wrong usage, 3 not running."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from command import agents, doctor, health, processes, service, settings, setup, supervisor, uninstall, update
from command.places import OWN_ROOT, Places, Problem, find, version_of

#: What a running Space hands to its server and, through it, to an agent's shell. A command typed there means
#: the install, not these values.
FROM_SERVER = ("HOST", "PORT", "XO_PROJECTS_ROOT", "AI_WORKSPACE_ROOT", "QUIRQ_PUBLIC_URL", "QUIRQ_RUNTIME_FILE",
               "QUIRQ_SECRETS_FILE", "QUIRQ_MANAGED_CONTAINER", "STAGE", "XO_SPACE_VERSION", "XO_SPACE_ENV_FILE",
               "XO_SPACE_SUPERVISED")


#: These stop Space and then go on. Typed in a terminal inside Space, that would end them half-way.
STOP_AND_GO_ON = ("restart", "update", "rollback", "setup", "uninstall")


def say(text: str, stream=None) -> None:
    # Nobody may be there to read it any more: a closed window must not stop an update half-way.
    with contextlib.suppress(OSError, ValueError):
        print(text, file=stream or sys.stdout, flush=True)


def agree(question: str, default: bool = False, unasked: bool = False) -> bool:
    """Ask on the terminal; ``unasked`` is the answer when there is no terminal."""
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout.isatty()):
        return unasked
    try:
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except (EOFError, OSError):
        return unasked
    return default if not answer else answer in ("y", "yes")


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="xo-space", description="Run, update and remove XO Space on this machine.")
    top.add_argument("--version", action="version", version=f"xo-space {version_of(OWN_ROOT) or 'unknown'}")
    words = top.add_subparsers(dest="word", metavar="command", required=True)

    def add(name: str, does: str) -> argparse.ArgumentParser:
        return words.add_parser(name, help=does, description=does)
    add("start", "start Space in the background")
    add("stop", "stop Space")
    add("restart", "stop Space and start it again")
    add("status", "whether Space runs, and where").add_argument("--json", action="store_true")
    logs = add("logs", "show what Space wrote to its log")
    logs.add_argument("-f", "--follow", action="store_true", help="go on showing new lines")
    logs.add_argument("-n", "--lines", type=int, default=50)
    add("open", "open Space in the browser")
    up = add("update", "install the newest version; goes back by itself if it doesn't work here")
    up.add_argument("--check", action="store_true", help="only say whether there is a newer version")
    up.add_argument("--to", "--version", dest="to", metavar="VERSION", help="this version instead of the newest")
    up.add_argument("--json", action="store_true")
    add("rollback", "go back to the version before").add_argument("--yes", action="store_true", help="don't ask")
    add("doctor", "check this install; changes nothing").add_argument("--json", action="store_true")
    gone = add("uninstall", "remove Space; your projects always stay")
    gone.add_argument("--yes", action="store_true", help="don't ask")
    gone.add_argument("--delete-data", action="store_true", help="also remove settings, sign-ins and chats")
    add("start-at-login", "whether Space starts when you log in").add_argument("choice", choices=("on", "off"))
    agent = add("agent", "see the agents, or install one")
    agent.add_argument("action", nargs="?", choices=("list", "install"), default="list")
    agent.add_argument("name", nargs="?")
    run = add("run", "run Space here until Ctrl-C: for a container or a sandbox image")
    run.add_argument("--service", action="store_true", help=argparse.SUPPRESS)
    put = add("setup", "used by the installer")
    put.add_argument("--from", dest="source", type=Path, default=OWN_ROOT)
    put.add_argument("--projects", metavar="DIR")
    for name in ("--no-service", "--no-start", "--no-open", "--yes"):
        put.add_argument(name, action="store_true")
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.word != "run" and os.environ.get("XO_SPACE_SUPERVISED"):
        for name in FROM_SERVER:
            os.environ.pop(name, None)
    os.umask(os.umask(0o022) | 0o002)           # nothing made here can be written by other users
    try:
        places = find()
        if args.word in STOP_AND_GO_ON and not os.environ.pop("XO_SPACE_ON_ITS_OWN", None) \
                and not getattr(args, "check", False) and (health.live(places) or health.leftover(places)):
            return on_its_own(sys.argv[1:] if argv is None else argv)
        return globals()[f"do_{args.word.replace('-', '_')}"](places, args) or 0
    except Problem as exc:
        print(f"{exc}", file=sys.stderr, flush=True)
        return 1
    except PermissionError as exc:
        print(f"No permission for {exc.filename}. XO Space needs no sudo; check who owns that file.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def on_its_own(words: list[str]) -> int:
    """Do it in a process that goes on when this terminal closes, and wait for it here."""
    doing = subprocess.Popen([str(OWN_ROOT / "bin" / "xo-space"), *words], start_new_session=True,
                             env={**os.environ, "XO_SPACE_ON_ITS_OWN": "1"})
    while True:
        try:
            code = doing.wait()
            return code if code >= 0 else 1
        except KeyboardInterrupt:
            with contextlib.suppress(ProcessLookupError):
                doing.send_signal(signal.SIGINT)        # Ctrl-C reaches only this one


def do_run(places: Places, args) -> int:
    one = supervisor.Supervisor(places, foreground=not args.service)
    try:
        code = one.run()
    except supervisor.AlreadyRuns as exc:
        if not args.service:
            raise
        print(f"{exc}", file=sys.stderr, flush=True)
        return 0                                # a failure would have the service manager try again for ever
    if one.again:                               # it went back to the older version: go on as that one
        launcher = str(places.launcher())
        os.execv(launcher, [launcher, *sys.argv[1:]])
    return code


def do_setup(places: Places, args) -> int:
    def answer(question: str, default: bool = False, unasked: bool = False) -> bool:
        return True if args.yes else agree(question, default, unasked)
    return setup.run(places, args.source.resolve(), args, say, answer)


def do_start(places: Places, args) -> int:
    with processes.only_one(places.command_lock):
        now = health.state(places)
        if now["state"] == "running":
            say(f"XO Space {now['version']} already runs at {now['url']}")
            return 0
        if now["state"] == "starting":          # or too busy to answer: never cut that short
            say("XO Space is starting already. Waiting for it …")
            why = health.wait(places)
            if why is None:
                say(f"XO Space runs at {health.state(places)['url']}")
                return 0
            if now.get("foreground"):
                raise Problem(f"XO Space runs in a terminal or a container here (xo-space run), but {why}.")
            service.stop(places)
        settings.record_shell(places)
        url = update.begin(places, say)
    say(f"XO Space {places.version()} runs at {url}")
    return 0


def do_stop(places: Places, args) -> int:
    with processes.only_one(places.command_lock):
        if not health.live(places) and not health.leftover(places):
            supervisor.refuse_older(places)
            say("XO Space isn't running.")
            return 0
        update.end(places)
    say("XO Space is stopped.")
    return 0


def do_restart(places: Places, args) -> int:
    if health.live(places).get("foreground"):
        raise Problem("Space runs in a terminal or a container here (xo-space run). Restart it there.")
    with processes.only_one(places.command_lock):
        update.end(places)
        settings.record_shell(places)
        url = update.begin(places, say)
    say(f"XO Space {places.version()} runs at {url}")
    return 0


def do_status(places: Places, args) -> int:
    now = health.state(places)
    manager = service.choose(places)
    now["runs_as"] = manager.kind
    now["start_at_login"] = manager.at_login and settings.load(places)["start_at_login"]
    if args.json:
        say(json.dumps(now))
    elif now["state"] == "stopped":
        say(f"XO Space {now['version'] or ''} is stopped. Start it with: xo-space start")
        if processes.is_held(places.engine_lock):
            say("Another Space, started another way, uses this state folder now.")
    else:
        word = "runs" if now["state"] == "running" else "is starting, not healthy yet,"
        say(f"XO Space {now['version']} {word} at {now['url']}")
        say(f"  as {manager.says}; " + ("starts at login" if now["start_at_login"] else "doesn't start at login"))
        choice = (agents.read(now["url"]) if now["state"] == "running" else {}).get("choice") or {}
        if choice:
            say(f"  agent: {choice.get('agent')}" + (f" ({choice['message']})" if choice.get("message") else ""))
    return 3 if now["state"] == "stopped" else 0


def do_logs(places: Places, args) -> int:
    for line in supervisor.tail(places.log, max(args.lines, 0)) if args.lines > 0 else []:
        say(line)
    if not args.follow:
        return 0
    size = places.log.stat().st_size if places.log.exists() else 0
    while True:
        time.sleep(0.5)
        now = places.log.stat().st_size if places.log.exists() else 0
        if now < size:
            size = 0                            # the log was cut
        if now > size:
            with open(places.log, "rb") as stream:
                stream.seek(size)
                block = stream.read()
            size += len(block)
            sys.stdout.write(block.decode("utf-8", errors="replace"))
            sys.stdout.flush()


def open_page(url: str) -> bool:
    """Open the browser if this machine has one to show."""
    if sys.platform == "darwin":
        argv = ["open", url]
    elif shutil.which("wslview"):
        argv = ["wslview", url]
    elif "microsoft" in os.uname().release.lower() and shutil.which("cmd.exe"):
        argv = ["cmd.exe", "/c", "start", url]
    elif (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which("xdg-open"):
        argv = ["xdg-open", url]
    else:
        return False
    try:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        return False
    return True


def do_open(places: Places, args) -> int:
    now = health.state(places)
    if now["state"] == "stopped":
        say("XO Space isn't running. Start it with: xo-space start")
        return 3
    if not open_page(now["url"]):
        say(f"Open this address in a browser: {now['url']}")
    return 0


def do_update(places: Places, args) -> int:
    tell = say if not args.json else lambda text: say(text, sys.stderr)
    if args.check:
        found = update.check(places)
        say(json.dumps(found) if args.json else
            f"{found['latest']} is available; {found['version']} is installed. Install it with: xo-space update"
            if found["available"] else f"XO Space {found['version']} is up to date.")
        return 0
    with processes.only_one(places.command_lock):
        done = update.update(places, args.to, tell)
    if args.json:
        say(json.dumps(done))
    elif not done["changed"]:
        say(f"XO Space {done['version']} is up to date.")
    else:
        say(f"Updated from {done['from']} to {done['version']}." + (f" It runs at {done['url']}" if done["url"] else ""))
    return 0


def do_rollback(places: Places, args) -> int:
    with processes.only_one(places.command_lock):
        done = update.rollback(places, say, lambda question: args.yes or agree(question))
    say(f"Went back from {done['from']} to {done['version']}." + (f" It runs at {done['url']}" if done["url"] else ""))
    return 0


def do_doctor(places: Places, args) -> int:
    found = list(doctor.look(places))
    if args.json:
        say(json.dumps([{"level": level, "what": what, "do": do} for level, what, do in found]))
    else:
        for level, what, do in found:
            say(f"  {level:<8} {what}" + (f"\n           → {do}" if do else ""))
    return 1 if any(level == doctor.BAD for level, _, _ in found) else 0


def do_uninstall(places: Places, args) -> int:
    with processes.only_one(places.command_lock):
        return uninstall.run(places, args.delete_data, args.yes, say, agree)


def do_start_at_login(places: Places, args) -> int:
    on = args.choice == "on"
    with processes.only_one(places.command_lock):
        settings.change(places, start_at_login=on, **({"service": True} if on else {}))
        manager = service.choose(places)
        if manager.kind == "plain":
            say(f"Space can't start at login here, because {manager.why}." if on else
                "Space doesn't start at login.")
            return 1 if on else 0
        manager.set_at_login(on)
    say("Space starts when you log in." if on else "Space doesn't start at login any more. A Space that runs now goes on.")
    return 0


def do_agent(places: Places, args) -> int:
    now = health.state(places)
    if now["state"] != "running":
        say("XO Space isn't running. Start it with: xo-space start")
        return 3
    if args.action == "install":
        answer = agents.read(now["url"])
        name = args.name or (answer.get("choice") or {}).get("wanted")
        if not name:
            raise Problem("Which one? xo-space agent list shows them.")
        agents.install(now["url"], name, lambda line: say(f"  {line}"))
        say(f"{name} is installed.")
        return 0
    answer = agents.read(now["url"])
    for name, word, answers in agents.rows(answer):
        say(f"  {name:<14} {word}{'   (answers here)' if answers else ''}")
    if message := (answer.get("choice") or {}).get("message"):
        say(message)
    return 0
