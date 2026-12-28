"""The xo-space command, end to end, with stand-ins: a small server instead of Space, programs that only record
what they are asked instead of systemd, and a home folder of its own. Nothing outside the temporary folder is
started, stopped or written. The real thing runs in .github/workflows/new-install.yml."""

import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import unittest
from hashlib import sha256
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "install"))

from command import database, processes, releases, service, settings, uninstall  # noqa: E402
from command.places import Places, Problem  # noqa: E402

SERVER = '''
import fcntl, http.server, json, os, sqlite3, sys
from pathlib import Path
FORMAT = {format}
if {broken}:
    print("the stand-in breaks here", flush=True)
    raise SystemExit(1)
state = Path(os.environ["QUIRQ_STATE_ROOT"])
(state / "engine").mkdir(parents=True, exist_ok=True)
(state / "run").mkdir(exist_ok=True)
lock = open(state / "run" / "engine.lock", "a+")        # the real server holds it as long as it runs
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
db = sqlite3.connect(state / "engine" / "xo.db")
found = db.execute("PRAGMA user_version").fetchone()[0]
if found > FORMAT:
    raise SystemExit("written by a newer Space")
db.execute("CREATE TABLE IF NOT EXISTS said (text)")
db.execute("PRAGMA user_version = %d" % FORMAT)
db.commit(); db.close()
(state / "seen-env.json").write_text(json.dumps(dict(os.environ)))

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        answer = {{"/health": {{"status": "healthy"}}, "/space/server/status": {{"pid": os.getpid()}},
                  "/api/chat/runtimes": {{"runtimes": [], "choice": {{"agent": "one", "wanted": "one",
                                        "state": "ready", "message": None}}}}}}.get(self.path)
        self.send_response(200 if answer else 404); self.end_headers()
        self.wfile.write(json.dumps(answer or {{}}).encode())
    def log_message(self, *_): pass

http.server.ThreadingHTTPServer((os.environ["HOST"], int(os.environ["PORT"])), Handler).serve_forever()
'''


def free_port() -> int:
    with socket.socket() as trial:
        trial.bind(("127.0.0.1", 0))
        return trial.getsockname()[1]


def script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip())
    path.chmod(0o755)


class World:
    """A home folder, releases to install from, and stand-ins for the programs of the system."""

    def __init__(self, root: Path) -> None:
        self.root, self.home, self.releases = root, root / "home", root / "releases"
        self.state = self.home / ".quirq"
        self.programs = self.home / ".local" / "share" / "xo-space"
        self.home.mkdir()
        self.port = free_port()
        script(root / "bin" / "systemctl", "#!/bin/sh\nexit 1\n")
        script(root / "bin" / "loginctl", "#!/bin/sh\nexit 1\n")
        self.env = {"HOME": str(self.home), "PATH": f"{root / 'bin'}:/usr/bin:/bin", "SHELL": "/bin/sh",
                    "XO_SPACE_RELEASES": str(self.releases), "LANG": "C.UTF-8"}

    def unpacked(self, version: str, *, format: int = 1, broken: bool = False) -> Path:
        top = self.root / f"build-{version}" / "xo-space"
        shutil.rmtree(top, ignore_errors=True)
        shutil.copytree(REPO / "install" / "command", top / "app" / "install" / "command",
                        ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("main.py", "run_space.py"):
            shutil.copy(REPO / "install" / name, top / "app" / "install" / name)
        (top / "app" / "server.py").write_text(SERVER.format(format=format, broken=broken))
        (top / "VERSION").write_text(version + "\n")
        script(top / "python" / "bin" / "python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        script(top / "bin" / "xo-space", '''
            #!/bin/sh
            here=$0
            while [ -L "$here" ]; do
              to=$(readlink "$here")
              case $to in /*) here=$to ;; *) here=$(dirname "$here")/$to ;; esac
            done
            root=$(cd "$(dirname "$here")/.." && pwd -P)
            exec "$root/python/bin/python3" -I -B "$root/app/install/main.py" "$@"
            ''')
        return top

    def publish(self, version: str, *, damaged: bool = False, **how) -> None:
        top = self.unpacked(version, **how)
        name = f"xo-space-{releases.platform_name()}.tar.gz"
        for folder in (self.releases / "download" / f"v{version}", self.releases / "latest" / "download"):
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
            with tarfile.open(folder / name, "w:gz") as packed:
                packed.add(top, "xo-space")
            digest = sha256((folder / name).read_bytes()).hexdigest()
            if damaged:
                with open(folder / name, "ab") as stream:
                    stream.write(b"x")
            (folder / "release.json").write_text(json.dumps({"version": version, "files": {
                releases.platform_name(): {"name": name, "sha256": digest, "size": 1}}}))

    def setup(self, version: str = "1.0.0", *options: str, **how) -> subprocess.CompletedProcess:
        self.state.joinpath("settings").mkdir(parents=True, exist_ok=True)
        env = self.state / "settings" / "space.env"
        if not env.exists():
            env.write_text(f"PORT={self.port}\n")
        top = self.unpacked(version, **how)
        return self.call(top / "bin" / "xo-space", "setup", "--from", str(top), "--no-open", *options)

    def xo(self, *words: str) -> subprocess.CompletedProcess:
        return self.call(self.home / ".local" / "bin" / "xo-space", *words)

    def call(self, *argv) -> subprocess.CompletedProcess:
        return subprocess.run([str(a) for a in argv], env=self.env, capture_output=True, text=True, timeout=120,
                              stdin=subprocess.DEVNULL, cwd=self.root)

    def status(self) -> dict:
        return json.loads(self.xo("status", "--json").stdout)

    def live(self) -> dict:
        return json.loads((self.state / "install" / "state.json").read_text())

    def say_in_database(self, text: str) -> None:
        with sqlite3.connect(self.state / "engine" / "xo.db") as db:
            db.execute("INSERT INTO said VALUES (?)", (text,))
        db.close()

    def said(self) -> list[str]:
        db = sqlite3.connect(self.state / "engine" / "xo.db")
        try:
            return [row[0] for row in db.execute("SELECT text FROM said")]
        finally:
            db.close()

    def end(self) -> None:
        """Whatever a failed test left running, and nothing else."""
        try:
            live = self.live()
        except (OSError, ValueError):
            return
        processes.stop(live.get("pid"), live.get("mark"), 10)
        processes.stop(live.get("server_pid"), live.get("server_mark"), 5)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="xo-install-")
        self.addCleanup(folder.cleanup)
        self.world = World(Path(folder.name).resolve())
        self.addCleanup(self.world.end)

    def fine(self, done: subprocess.CompletedProcess) -> str:
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout


class LifeTests(Case):
    def test_install_start_stop_and_uninstall(self) -> None:
        world = self.world
        said = self.fine(world.setup())
        self.assertIn(f"http://localhost:{world.port}", said)
        self.assertIn("no service manager", said)
        now = world.status()
        self.assertEqual((now["state"], now["version"], now["runs_as"]), ("running", "1.0.0", "plain"))
        self.assertTrue((world.home / "xo-projects").is_dir())
        self.assertEqual(world.xo("status").returncode, 0)

        self.assertIn("already runs", self.fine(world.xo("start")))
        second = world.xo("run")
        self.assertEqual(second.returncode, 1)
        self.assertIn("already runs on this state folder", second.stderr)

        before = world.live()
        self.fine(world.xo("restart"))
        self.assertNotEqual(world.live()["server_pid"], before["server_pid"])

        self.fine(world.xo("stop"))
        self.assertEqual(world.xo("status").returncode, 3)
        self.assertIsNone(processes.started(before["pid"]))
        self.fine(world.xo("stop"))

        self.fine(world.xo("start"))
        self.fine(world.xo("uninstall", "--yes"))
        self.assertFalse(world.programs.exists())
        self.assertFalse(os.path.lexists(world.home / ".local/bin/xo-space"))
        self.assertTrue((world.state / "engine" / "xo.db").exists())
        self.assertTrue((world.home / "xo-projects").is_dir())
        self.assertFalse((world.home / ".profile").exists())            # setup made it, for its one line

        self.fine(world.setup("1.0.0"))
        self.fine(world.xo("uninstall", "--yes", "--delete-data"))
        self.assertFalse(world.state.exists())
        self.assertTrue((world.home / "xo-projects").is_dir())

    def test_a_server_that_ends_is_started_again(self) -> None:
        self.fine(self.world.setup())
        first = self.world.live()["server_pid"]
        os.kill(first, signal.SIGKILL)
        self.assertTrue(processes.wait_for(
            lambda: self.world.status()["state"] == "running" and self.world.live()["server_pid"] != first, 20))

    def test_a_server_whose_supervisor_was_killed_is_ended_before_the_next_start(self) -> None:
        self.fine(self.world.setup())
        left = self.world.live()
        os.kill(left["pid"], signal.SIGKILL)
        time.sleep(0.3)
        self.assertIsNotNone(processes.started(left["server_pid"]))
        self.fine(self.world.xo("start"))
        self.assertIsNone(processes.started(left["server_pid"]))
        self.assertEqual(self.world.status()["state"], "running")

    def test_stop_ends_a_server_whose_supervisor_was_killed(self) -> None:
        self.fine(self.world.setup())
        left = self.world.live()
        os.kill(left["pid"], signal.SIGKILL)
        self.assertTrue(processes.wait_for(lambda: processes.started(left["pid"]) is None, 10))
        self.fine(self.world.xo("stop"))
        self.assertIsNone(processes.started(left["server_pid"]))

    def test_a_download_without_the_web_pages_says_so(self) -> None:
        self.assertIn("XO_UI_DIR=", self.fine(self.world.setup("1.0.0", "--no-start")))
        with open(self.world.state / "settings" / "space.env", "a") as stream:
            stream.write("XO_UI_DIR=/somewhere\n")
        self.assertNotIn("no web pages", self.fine(self.world.setup("1.0.0", "--no-start")))

    def test_stopped_from_the_page_stays_stopped(self) -> None:
        self.fine(self.world.setup())
        (self.world.state / "install" / "stop-requested").write_text("1")
        os.kill(self.world.live()["server_pid"], signal.SIGTERM)
        self.assertTrue(processes.wait_for(lambda: self.world.status()["state"] == "stopped", 10))

    def test_a_start_that_fails_says_why_and_leaves_nothing_running(self) -> None:
        done = self.world.setup(broken=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn("the stand-in breaks here", done.stderr)
        self.assertFalse(processes.is_held(self.world.state / "install" / "running.lock"))

    def test_a_space_started_another_way_is_left_alone(self) -> None:
        lock = processes.Lock(self.world.state / "run" / "engine.lock")
        self.assertTrue(lock.take())
        self.addCleanup(lock.drop)
        done = self.world.setup()
        self.assertIn("Installed, but not started", self.fine(done))
        self.assertEqual(self.world.xo("start").returncode, 1)

    def test_an_older_install_is_taken_over_where_it_is(self) -> None:
        world = self.world
        old, state, projects = world.root / "old/xo-space", world.root / "old/.quirq", world.root / "old"
        old.mkdir(parents=True)
        state.mkdir()
        (old / ".env").write_text(f"AGENT_NAME=one\nPORT={world.port}\nSTAGE=beta\nQUIRQ_STATE_ROOT=/elsewhere\n"
                                  "SECRET='a b' # why\n")
        pointer = world.home / ".config" / "quirq" / "install.json"
        pointer.parent.mkdir(parents=True)
        pointer.write_text(json.dumps({"repo_dir": str(old), "state_root": str(state), "port": 5003,
                                       "projects_root": str(projects)}))
        top = world.unpacked("1.0.0")
        self.addCleanup(lambda: setattr(world, "state", state) or world.end())
        self.fine(world.call(top / "bin/xo-space", "setup", "--from", str(top), "--no-open"))
        env = json.loads((state / "seen-env.json").read_text())
        self.assertEqual({k: env.get(k) for k in ("AGENT_NAME", "SECRET", "STAGE", "QUIRQ_STATE_ROOT", "XO_PROJECTS_ROOT")},
                         {"AGENT_NAME": "one", "SECRET": "a b", "STAGE": "local", "QUIRQ_STATE_ROOT": str(state),
                          "XO_PROJECTS_ROOT": str(projects)})
        self.assertTrue((old / ".env").exists())
        self.assertEqual((state / "settings" / "space.env").stat().st_mode & 0o777, 0o600)
        self.fine(world.xo("stop"))

    def test_uninstall_leaves_what_is_not_ours(self) -> None:
        world = self.world
        self.fine(world.setup("1.0.0", "--no-start"))
        (world.programs / "mine.txt").write_text("keep")
        self.fine(world.xo("uninstall", "--yes"))
        self.assertEqual([p.name for p in world.programs.iterdir()], ["mine.txt"])

    def test_program_and_data_inside_one_another_are_refused(self) -> None:
        self.world.env["QUIRQ_STATE_ROOT"] = str(self.world.programs / "state")
        done = self.world.setup()
        self.assertEqual(done.returncode, 1)
        self.assertIn("can't be inside one another", done.stderr)

    def test_data_that_another_space_uses_is_not_deleted(self) -> None:
        world = self.world
        self.fine(world.setup("1.0.0", "--no-start"))
        lock = processes.Lock(world.state / "run" / "engine.lock")
        self.assertTrue(lock.take())
        self.addCleanup(lock.drop)
        done = world.xo("uninstall", "--yes", "--delete-data")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Another XO Space", done.stderr)
        self.assertTrue(world.state.is_dir() and world.programs.is_dir())

    def test_a_restart_goes_on_when_its_terminal_is_closed(self) -> None:
        world = self.world
        self.fine(world.setup())
        before = world.live()
        typed = subprocess.Popen([str(world.home / ".local/bin/xo-space"), "restart"], env=world.env, cwd=world.root,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True)
        gone = processes.wait_for(lambda: processes.started(before["pid"]) is None, 20, 0.01)
        typed.stdout.close()
        os.killpg(typed.pid, signal.SIGKILL)
        typed.wait()
        self.assertTrue(gone)
        self.assertTrue(processes.wait_for(lambda: world.status()["state"] == "running", 30))
        self.assertNotEqual(world.live()["pid"], before["pid"])
        # The command itself ends a moment later; the temporary folder must not go before that.
        self.assertTrue(processes.wait_for(lambda: not processes.is_held(world.state / "install/command.lock"), 20))

    def test_a_service_that_finds_space_running_ends_without_an_error(self) -> None:
        self.fine(self.world.setup())
        self.fine(self.world.xo("run", "--service"))
        self.assertEqual(self.world.status()["state"], "running")

    def test_a_command_of_someone_else_is_not_replaced(self) -> None:
        script(self.world.home / ".local/bin/xo-space", "#!/bin/sh\necho mine\n")
        done = self.world.setup()
        self.assertEqual(done.returncode, 1)
        self.assertIn("already exists", done.stderr)
        self.assertFalse((self.world.programs / "current").exists())


class UpdateTests(Case):
    def test_update_and_rollback_with_the_same_database_format_lose_nothing(self) -> None:
        world = self.world
        self.fine(world.setup())
        world.publish("1.1.0")
        self.assertIn("1.1.0 is available", self.fine(world.xo("update", "--check")))
        self.fine(world.xo("update"))
        self.assertEqual((world.status()["state"], world.status()["version"]), ("running", "1.1.0"))
        self.assertIn("up to date", self.fine(world.xo("update")))
        world.say_in_database("after the update")
        self.fine(world.xo("rollback"))
        self.assertEqual(world.status()["version"], "1.0.0")
        self.assertEqual(world.said(), ["after the update"])

    def test_rollback_over_a_new_database_format_asks_and_puts_the_backup_back(self) -> None:
        world = self.world
        self.fine(world.setup())
        world.say_in_database("before")
        world.publish("1.1.0", format=2)
        self.fine(world.xo("update"))
        world.say_in_database("after")
        refused = world.xo("rollback")
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(world.status()["version"], "1.1.0")
        self.fine(world.xo("rollback", "--yes"))
        self.assertEqual((world.status()["state"], world.status()["version"]), ("running", "1.0.0"))
        self.assertEqual(world.said(), ["before"])
        self.assertTrue(list((world.state / "install" / "backups").glob("*/replaced/xo.db")))

    def test_an_update_that_does_not_start_goes_back_by_itself(self) -> None:
        world = self.world
        self.fine(world.setup())
        world.say_in_database("mine")
        world.publish("1.1.0", broken=True)
        done = world.xo("update")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Space is back on 1.0.0", done.stderr)
        self.assertIn("the stand-in breaks here", done.stderr)
        self.assertEqual((world.status()["state"], world.status()["version"]), ("running", "1.0.0"))
        self.assertEqual(world.said(), ["mine"])
        self.assertFalse((world.state / "install" / "update.json").exists())

    def test_an_update_that_was_cut_off_is_undone_by_the_next_start(self) -> None:
        world = self.world
        self.fine(world.setup())
        self.fine(world.xo("stop"))
        places = Places(world.programs, world.state)
        shutil.copytree(world.unpacked("1.1.0", broken=True), world.programs / "versions" / "1.1.0")
        backup = database.back_up(places, "1.0.0")
        places.journal.write_text(json.dumps({"from": "1.0.0", "to": "1.1.0", "backup": str(backup)}))
        releases.use(places, "1.1.0")
        runs = subprocess.Popen([str(places.launcher()), "run", "--service"], env=world.env, cwd=world.root,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(runs.wait)
        self.addCleanup(runs.terminate)
        self.assertTrue(processes.wait_for(lambda: world.status()["state"] == "running", 30))
        self.assertEqual(world.status()["version"], "1.0.0")
        self.assertFalse(places.journal.exists())

    def test_a_backup_that_was_half_put_back_is_put_back_again(self) -> None:
        world = self.world
        self.fine(world.setup())
        world.say_in_database("mine")
        self.fine(world.xo("stop"))
        places = Places(world.programs, world.state)
        shutil.copytree(world.unpacked("1.1.0"), world.programs / "versions" / "1.1.0")
        backup = database.back_up(places, "1.0.0")
        journal = {"from": "1.0.0", "to": "1.1.0", "backup": str(backup), "restoring": str(backup),
                   "restoring_for": "1.0.0"}
        for step in ("nothing moved", "database moved away", "backup in place"):
            for start in (["start"], ["run", "--service"]):
                with self.subTest(step=step, start=start):
                    releases.use(places, "1.1.0")
                    shutil.rmtree(backup / "replaced", ignore_errors=True)
                    if step != "nothing moved":
                        (backup / "replaced").mkdir()
                        shutil.copy(places.database, backup / "replaced" / "xo.db")
                        places.database.unlink()
                    if step == "backup in place":
                        shutil.copy(backup / "xo.db", places.database)
                    places.journal.write_text(json.dumps(journal))
                    runs = subprocess.Popen([str(places.launcher()), *start], env=world.env, cwd=world.root,
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
                    self.assertTrue(processes.wait_for(lambda: world.status()["state"] == "running", 30))
                    self.assertEqual(world.status()["version"], "1.0.0")
                    self.assertEqual(world.said(), ["mine"])
                    self.assertFalse(places.journal.exists())
                    self.assertTrue((backup / "replaced" / "xo.db").exists())
                    self.fine(world.xo("stop"))
                    runs.wait(20)

    def test_the_backup_stays_until_the_version_before_runs_again(self) -> None:
        world = self.world
        self.fine(world.setup())
        world.publish("1.1.0", broken=True)
        old = world.programs / "versions" / "1.0.0" / "app" / "server.py"
        old.write_text("raise SystemExit(1)\n")
        done = world.xo("update")
        self.assertEqual(done.returncode, 1)
        self.assertIn("doesn't start either", done.stderr)
        self.assertTrue(list((world.state / "install" / "backups").glob("*/xo.db")))

    def test_an_update_after_the_supervisor_was_killed(self) -> None:
        world = self.world
        self.fine(world.setup())
        left = world.live()
        os.kill(left["pid"], signal.SIGKILL)
        self.assertTrue(processes.wait_for(lambda: processes.started(left["pid"]) is None, 10))
        world.publish("1.1.0")
        self.fine(world.xo("update"))
        self.assertIsNone(processes.started(left["server_pid"]))
        self.assertEqual((world.status()["state"], world.status()["version"]), ("running", "1.1.0"))

    def test_a_damaged_download_changes_nothing(self) -> None:
        world = self.world
        self.fine(world.setup())
        before = world.live()
        world.publish("1.1.0", damaged=True)
        done = world.xo("update")
        self.assertIn("checksum", done.stderr)
        self.assertEqual(world.live(), before)
        self.assertEqual(list(world.programs.glob(".new.*")), [])

    def test_a_stopped_space_stays_stopped_after_an_update(self) -> None:
        self.fine(self.world.setup())
        self.fine(self.world.xo("stop"))
        self.world.publish("1.1.0")
        self.fine(self.world.xo("update"))
        self.assertEqual((self.world.status()["state"], self.world.status()["version"]), ("stopped", "1.1.0"))

    def test_an_older_release_is_never_an_update(self) -> None:
        self.fine(self.world.setup("2.0.0"))
        self.world.publish("1.9.0")
        self.assertIn("up to date", self.fine(self.world.xo("update")))
        self.assertIn("older than the version in use", self.world.xo("update", "--to", "1.9.0").stderr)
        self.assertEqual(self.world.status()["version"], "2.0.0")

    def test_running_the_installer_again_updates(self) -> None:
        self.fine(self.world.setup("1.0.0"))
        self.assertIn("Updated from 1.0.0 to 1.1.0", self.fine(self.world.setup("1.1.0")))
        self.assertEqual((self.world.status()["state"], self.world.status()["version"]), ("running", "1.1.0"))


class ServiceTests(Case):
    """systemd's part, with a systemctl that writes down what it is asked and starts what the unit names."""

    def setUp(self) -> None:
        super().setUp()
        world = self.world
        self.unit = world.home / ".config/systemd/user/xo-space.service"
        script(world.root / "bin" / "systemctl", f'''
            #!/bin/sh
            echo "$*" >> "{world.root}/asked"
            case "$2" in
              start) setsid "{world.programs}/current/bin/xo-space" run --service >/dev/null 2>&1 </dev/null & ;;
              enable) touch "{world.root}/enabled" ;;
              disable) rm -f "{world.root}/enabled" ;;
              is-enabled) [ -e "{world.root}/enabled" ] && echo enabled || echo disabled ;;
            esac
            exit 0
            ''')

    def test_a_service_that_starts_at_login_until_told_not_to(self) -> None:
        world = self.world
        self.assertIn("starts when you log in", self.fine(world.setup()))
        unit = self.unit.read_text()
        self.assertIn(f'ExecStart="{world.programs}/current/bin/xo-space" run --service', unit)
        self.assertIn("KillMode=process", unit)
        self.assertTrue((world.root / "enabled").exists())
        self.assertEqual(world.status()["runs_as"], "systemd")
        self.fine(world.xo("start-at-login", "off"))
        self.assertFalse((world.root / "enabled").exists())
        self.assertFalse(world.status()["start_at_login"])
        self.fine(world.xo("restart"))
        self.assertFalse((world.root / "enabled").exists())
        self.fine(world.xo("uninstall", "--yes"))
        self.assertFalse(self.unit.exists())

    def test_no_service_when_an_agent_with_its_own_gateway_runs_under_space(self) -> None:
        world = self.world
        places = Places(world.programs, world.state)
        self.fine(world.setup("1.0.0", "--no-start"))
        manifest = places.root() / "app" / service.AGENTS / "with_gateway/manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"name": "with_gateway", "binary": "gw-stand-in"}))
        with open(places.env_file, "a") as stream:
            stream.write("AGENT_NAME=with_gateway\n")
        said = self.fine(world.xo("start"))
        self.assertIn("with_gateway's own gateway runs under Space", said)
        self.assertFalse(self.unit.exists())
        self.assertEqual(world.status()["runs_as"], "plain")

    def test_no_service_option(self) -> None:
        self.fine(self.world.setup("1.0.0", "--no-service"))
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.world.status()["runs_as"], "plain")

    def test_launchd_files(self) -> None:
        import plistlib
        places = Places(self.world.home / ".local/share/xo-space", self.world.state)
        with mock.patch.dict(os.environ, HOME=str(self.world.home)):
            agent = service.Launchd(places)
            agent.set_at_login(True)
            made = plistlib.loads(agent.login_file.read_bytes())
            self.assertEqual((made["Label"], made["RunAtLoad"], made["KeepAlive"], made["AbandonProcessGroup"]),
                             ("xo-space", True, {"SuccessfulExit": False}, True))
            agent.set_at_login(False)
            self.assertFalse(agent.login_file.exists())
            self.assertTrue(agent.other_file.exists())


class PartTests(unittest.TestCase):
    def test_order_of_versions(self) -> None:
        self.assertEqual(sorted(["1.10.0", "1.2.0", "1.10.0-rc.2", "1.10.0-rc.10"], key=releases.order),
                         ["1.2.0", "1.10.0-rc.2", "1.10.0-rc.10", "1.10.0"])

    def test_only_https_or_a_folder(self) -> None:
        with mock.patch.dict(os.environ, XO_SPACE_RELEASES="http://example.com/x"), self.assertRaises(Problem):
            releases.look()

    def test_a_busy_port(self) -> None:
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            self.assertGreater(settings.pick_port("127.0.0.1", port, exact=False), port)
            with self.assertRaises(Problem):
                settings.pick_port("127.0.0.1", port, exact=True)

    @unittest.skipUnless(socket.has_ipv6, "needs IPv6")
    def test_a_port_that_is_busy_on_the_other_localhost(self) -> None:
        with socket.socket(socket.AF_INET6) as other:
            try:
                other.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                other.bind(("::1", 0))
            except OSError:
                self.skipTest("this machine has no ::1")
            other.listen()
            self.assertFalse(settings.port_free("127.0.0.1", other.getsockname()[1]))

    def test_our_line_leaves_a_profile_as_it_was(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            profile = Path(folder) / "profile"
            profile.write_bytes(b"one\r\nexport PATH=x  # added by xo-space\ntw\xff\n")
            uninstall._clean_profile(str(profile), True)
            self.assertEqual(profile.read_bytes(), b"one\r\ntw\xff\n")

    def test_the_program_has_what_the_command_looks_for(self) -> None:
        # Without the manifests, no gateway would ever be found, and a restart of the service would end one.
        found = [json.loads(p.read_text()) for p in (REPO / service.AGENTS).glob("*/manifest.json")]
        self.assertTrue(any(m.get("binary") and m.get("boot_rank") is None for m in found))
        self.assertTrue((REPO / "server.py").is_file())

    def test_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "x.env"
            file.write_text("# A=0\nA=1 # one\nexport B='two # 2' # why\nC=\n D = \"x\"\nE=a#b\nnot a line\n")
            self.assertEqual(settings.read_env(file), {"A": "1", "B": "two # 2", "C": "", "D": "x", "E": "a#b"})

    def test_a_process_is_ours_only_with_its_start_time(self) -> None:
        self.assertTrue(processes.is_same(os.getpid(), processes.started(os.getpid())))
        self.assertFalse(processes.is_same(os.getpid(), "another time"))

    def test_the_command_names_no_agent(self) -> None:
        names = {f.parent.name for f in (REPO / service.AGENTS).glob("*/manifest.json")}
        self.assertTrue(names)
        for file in (REPO / "install").rglob("*.py"):
            text = file.read_text(encoding="utf-8")
            self.assertEqual([n for n in names if n in text], [], file)


if __name__ == "__main__":
    unittest.main()
