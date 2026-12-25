"""The new installer's download: install/install.sh, install/build.py and the lock.

Every run of install.sh here uses a temporary home folder and a made-up release in a local folder, whose
xo-space command only writes down what it was given.
"""

import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

INSTALL = Path(__file__).resolve().parents[2] / "install"
SCRIPT = INSTALL / "install.sh"

spec = importlib.util.spec_from_file_location("xo_space_build", INSTALL / "build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)

STAND_IN = """#!/bin/sh
printf '%s\\n' "$@" > "$HOME/arguments"
[ -f "$3/VERSION" ] && cat "$3/VERSION" > "$HOME/version"
exit "${STAND_IN_EXIT:-0}"
"""


class InstallScript(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.top = Path(folder.name).resolve()
        self.home = self.top / "home"
        self.bin = self.top / "bin"
        self.space = self.home / "space folder"
        self.releases = self.top / "releases"
        self.home.mkdir()
        self.bin.mkdir()
        self.stand_in("uname", 'case $1 in -m) echo "${CPU:-x86_64}" ;; *) echo "${SYSTEM:-Linux}" ;; esac')
        self.stand_in("getconf", 'case $1 in LONG_BIT) echo 64 ;; *) echo "glibc ${LIBC:-2.39}" ;; esac')
        self.make_release("latest/download", "2.4.0")

    def stand_in(self, name, body):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def make_release(self, where, version, platform="linux-x86_64"):
        folder = self.releases / where
        folder.mkdir(parents=True, exist_ok=True)
        with tarfile.open(folder / f"xo-space-{platform}.tar.gz", "w:gz") as tar:
            for name, text, mode in (("bin/xo-space", STAND_IN, 0o777), ("VERSION", version + "\n", 0o666)):
                entry = tarfile.TarInfo(f"xo-space/{name}")
                entry.size, entry.mode = len(text), mode
                tar.addfile(entry, io.BytesIO(text.encode()))
        build.write_release(folder, version)
        return folder

    def run_script(self, *options, script=None, **env):
        env = {"PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(self.home),
               "XO_SPACE_HOME": str(self.space), "XO_SPACE_RELEASES": str(self.releases), **env}
        env = {name: value for name, value in env.items() if value is not None}
        text = SCRIPT.read_bytes() if script is None else script
        # A new session has no terminal, so the script can't find the one the tests run in.
        return subprocess.run(["sh", "-s", "--", *options], input=text, env=env, cwd=self.top, capture_output=True,
                              timeout=60, start_new_session=True)

    def arguments(self):
        path = self.home / "arguments"
        return path.read_text().splitlines() if path.exists() else None

    def assertRefused(self, done, words):
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn(words, done.stderr.decode())
        self.assertIsNone(self.arguments())
        self.assertNothingLeft()

    def assertNothingLeft(self):
        self.assertEqual(list(self.space.glob(".new.*")), [])

    def test_hands_over_to_setup(self):
        done = self.run_script("--no-open", "--projects", "/my projects", "--yes")
        self.assertEqual(done.returncode, 0, done.stderr)
        setup, option, folder, *rest = self.arguments()
        self.assertEqual((setup, option), ("setup", "--from"))
        self.assertRegex(folder, rf"^{re.escape(str(self.space))}/\.new\.\w+/xo-space$")
        self.assertEqual(rest, ["--no-open", "--projects", "/my projects", "--yes"])
        self.assertEqual((self.home / "version").read_text(), "2.4.0\n")
        self.assertNothingLeft()

    def test_unpacked_files_are_not_writable_by_others(self):
        self.make_release("latest/download", "2.4.0")
        self.stand_in("chmod", '/bin/chmod "$@"; ls -l "$3/bin/xo-space" "$3/VERSION" > "$HOME/modes"')
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual([line[5] + line[8] for line in (self.home / "modes").read_text().splitlines()], ["--", "--"])

    def test_passes_on_setups_exit_code(self):
        self.assertEqual(self.run_script(STAND_IN_EXIT="7").returncode, 7)
        self.assertNothingLeft()

    def test_default_folder(self):
        self.assertEqual(self.run_script(XO_SPACE_HOME=None).returncode, 0)
        self.assertTrue(self.arguments()[2].startswith(f"{self.home}/.local/share/xo-space/.new."))

    def test_picks_a_version(self):
        self.make_release("download/v2.3.1", "2.3.1")
        for options, env in ((["--version", "2.3.1"], {}), (["--version=v2.3.1"], {}),
                             ([], {"XO_SPACE_VERSION_WANTED": "2.3.1"})):
            with self.subTest(options=options, env=env):
                done = self.run_script(*options, **env)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual((self.home / "version").read_text(), "2.3.1\n")
                self.assertEqual(len(self.arguments()), 3)

    def test_a_version_that_is_not_there(self):
        self.assertRefused(self.run_script("--version", "9.9.9"), "could not be copied")
        self.assertRefused(self.run_script("--version", "../../latest"), "is not a version")

    def test_wrong_checksum(self):
        with (self.releases / "latest/download/xo-space-linux-x86_64.tar.gz").open("ab") as file:
            file.write(b"more")
        self.assertRefused(self.run_script(), "doesn't match its checksum")

    def test_cut_download(self):
        archive = self.releases / "latest/download/xo-space-linux-x86_64.tar.gz"
        archive.write_bytes(archive.read_bytes()[:-20])
        self.assertRefused(self.run_script(), "doesn't match its checksum")

    def test_missing_checksum(self):
        sums = self.releases / "latest/download/SHA256SUMS"
        sums.write_text("a" * 64 + "  other-xo-space-linux-x86_64.tar.gz\n")
        self.assertRefused(self.run_script(), "has no checksum")

    def test_a_cut_script_runs_nothing(self):
        script = SCRIPT.read_bytes()
        lines = script.splitlines(keepends=True)
        self.assertEqual(lines[-1], b'main "$@"\n')
        without_last = len(script) - len(lines[-1])
        for length in [*range(0, without_last, 997), without_last]:
            self.run_script(script=script[:length])
            self.assertEqual(list(self.home.iterdir()), [], f"cut after {length} bytes")

    def test_machines_it_does_not_run_on(self):
        for env, words in (({"SYSTEM": "FreeBSD"}, "Linux and macOS"), ({"CPU": "riscv64"}, "processor"),
                           ({"SYSTEM": "MINGW64_NT-10.0"}, "WSL"), ({"LIBC": "2.17"}, "too old")):
            with self.subTest(env=env):
                self.assertRefused(self.run_script(**env), words)
        self.stand_in("getconf", "exit 1")
        self.stand_in("ldd", "echo 'musl libc (x86_64)' >&2; exit 1")
        self.assertRefused(self.run_script(), "Alpine")

    def test_picks_the_platform(self):
        self.make_release("latest/download", "arm", "linux-arm64")
        self.make_release("latest/download", "mac", "macos-arm64")
        self.stand_in("sw_vers", "echo 15.1")
        self.stand_in("sysctl", "echo 1")
        for env, version in (({"CPU": "aarch64"}, "arm\n"), ({"SYSTEM": "Darwin", "CPU": "arm64"}, "mac\n"),
                             ({"SYSTEM": "Darwin", "CPU": "x86_64"}, "mac\n")):      # x86_64: under Rosetta
            with self.subTest(env=env):
                self.assertEqual(self.run_script(**env).returncode, 0)
                self.assertEqual((self.home / "version").read_text(), version)

    def test_refuses_what_it_was_not_given_right(self):
        for options, env, words in (
            (["--nonsense"], {}, "is not an option"), (["--projects"], {}, "needs a value"),
            ([], {"HOME": None}, "HOME is not set"), ([], {"XO_SPACE_HOME": "here"}, "must be a full path"),
            ([], {"XO_SPACE_RELEASES": "http://example.com/x"}, "must be an https address"),
            ([], {"XO_SPACE_RELEASES": "http://localhost:1@example.com/x"}, "user name"),
        ):
            with self.subTest(words=words):
                self.assertRefused(self.run_script(*options, **env), words)

    def test_too_little_disk_space(self):
        self.stand_in("df", "echo Filesystem; echo '/dev/my disk 1000000 900000 100000 90% /a b'")
        self.assertRefused(self.run_script(), "there are 97 MB")


class Build(unittest.TestCase):
    def test_what_is_left_out(self):
        for name in ("tests/test_x.py", ".github/workflows/ci.yml", "brand/screenshots/setup.png", "README.md",
                     "install.sh", "cowork-api.sh", "requirements.txt", "plugins/quirq/x.py", "install/build.py",
                     "install/requirements.lock"):
            self.assertTrue(build.is_left_out(name), name)
        for name in ("server.py", "LICENSE", ".agents/skills/default/SKILL.md", "install/main.py", "install/install.sh",
                     "install/README.md", "app/services/ui_build/README.md", "app/agents/opencode/runtime/plugin/x.js", "scripts/install_shared_deps.sh"):
            self.assertFalse(build.is_left_out(name), name)

    def test_release_files(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "xo-space-linux-arm64.tar.gz").write_bytes(b"one")
            (folder / "xo-space-other.tar.gz").write_bytes(b"not a platform")
            build.write_release(folder, "2.4.0")
            sha256 = hashlib.sha256(b"one").hexdigest()
            self.assertEqual(json.loads((folder / "release.json").read_text()), {"version": "2.4.0", "files": {
                "linux-arm64": {"name": "xo-space-linux-arm64.tar.gz", "sha256": sha256, "size": 3}}})
            self.assertEqual((folder / "SHA256SUMS").read_text(), f"{sha256}  xo-space-linux-arm64.tar.gz\n")
        with tempfile.TemporaryDirectory() as name, self.assertRaises(build.BuildFailed):
            build.write_release(Path(name), "2.4.0")

    def test_relocatable_script_runs_the_python_beside_it(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name).resolve() / "a folder"
            build.write_program(folder / "tool", build.relocatable_script("json.tool:main"))
            build.write_program(folder / "python3", f'#!/bin/sh\necho "beside $0"\nexec "{sys.executable}" "$@"\n')
            moved = folder.rename(folder.with_name("moved here"))
            (moved.parent / "link").symlink_to("moved here/tool")
            done = subprocess.run([str(moved.parent / "link"), "-"], input="[1]", capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(f"beside {moved}/python3", done.stdout)
            self.assertNotIn(name, (moved / "tool").read_text())

    def test_the_command_finds_its_folder(self):
        with tempfile.TemporaryDirectory() as name:
            top = Path(name).resolve()
            build.write_program(top / "versions/1/bin/xo-space", build.COMMAND)
            build.write_program(top / "versions/1/python/bin/python3", "#!/bin/sh\nprintf '%s\\n' \"$0\" \"$@\"\n")
            (top / "current").symlink_to("versions/1")
            (top / "xo-space").symlink_to(top / "current/bin/xo-space")
            done = subprocess.run([str(top / "xo-space"), "logs", "a b"], capture_output=True, text=True, check=True)
            root = f"{top}/versions/1"
            self.assertEqual(done.stdout.splitlines(), [f"{root}/python/bin/python3", "-I", "-B",
                                                        f"{root}/app/install/main.py", "logs", "a b"])

    def test_packing_twice_gives_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name) / "xo-space"
            build.write_program(root / "bin/xo-space", "#!/bin/sh\n")
            (root / "link").symlink_to("bin/xo-space")
            build.pack(root, Path(name) / "one", 5)
            os.utime(root / "bin/xo-space", (1, 1))
            build.pack(root, Path(name) / "two", 5)
            self.assertEqual((Path(name) / "one").read_bytes(), (Path(name) / "two").read_bytes())
            with tarfile.open(Path(name) / "one") as tar:
                self.assertEqual(tar.getnames(), ["xo-space", "xo-space/bin", "xo-space/bin/xo-space", "xo-space/link"])
                self.assertEqual(tar.getmember("xo-space/link").linkname, "bin/xo-space")


class Pins(unittest.TestCase):
    def test_the_lock_covers_requirements_and_has_checksums(self):
        def name_of(line):
            return re.match(r"[A-Za-z0-9._-]+", line)[0].lower().replace("_", "-")

        lock = (INSTALL / "requirements.lock").read_text().replace("\\\n", " ")
        entries = [line for line in lock.splitlines() if line and not line.lstrip().startswith("#")]
        for line in entries:
            self.assertRegex(line, r"^[a-z0-9.-]+==\S+ .*--hash=sha256:[0-9a-f]{64}")
        wanted = [line for line in (INSTALL / "requirements.in").read_text().splitlines() if line and line[0] != "#"]
        self.assertLessEqual({name_of(line) for line in wanted}, {name_of(line) for line in entries})

    def test_every_platform_has_a_python(self):
        pins = json.loads((INSTALL / "python-build.json").read_text())
        self.assertEqual(set(pins["platforms"]), set(build.PLATFORMS))
        self.assertEqual(set(build.WHEEL_PLATFORMS), set(build.PLATFORMS))
        for pin in pins["platforms"].values():
            self.assertRegex(pin["sha256"], r"^[0-9a-f]{64}$")
            self.assertIn(f"/{pins['release']}/cpython-{pins['python']}%2B{pins['release']}-", pin["url"])


if __name__ == "__main__":
    unittest.main()
