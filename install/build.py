#!/usr/bin/env python3
"""Build one download of XO Space, on the platform it is for, or write the release files.

    python install/build.py --version 2.4.0 --out DIR [--platform P] [--cache DIR]
    python install/build.py --release DIR --version 2.4.0

The first makes DIR/xo-space-<platform>.tar.gz and leaves the same thing unpacked in DIR/<platform>/xo-space.
The second writes release.json and SHA256SUMS for the downloads in DIR. install/README.md has the layout.
Standard library only, Python 3.12 or newer.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import platform as machine
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
PLATFORMS = ("linux-x86_64", "linux-arm64", "macos-x86_64", "macos-arm64")
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+.][0-9A-Za-z.+-]+)?")

#: The oldest systems the libraries may need: glibc 2.28 and macOS 11. Naming them keeps a new build
#: machine from choosing files that only run on a system as new as itself.
WHEEL_PLATFORMS = {
    "linux-x86_64": [f"manylinux_2_{n}_x86_64" for n in (28, 27, 26, 24, 17, 12, 5)] + ["manylinux2014_x86_64"],
    "linux-arm64": [f"manylinux_2_{n}_aarch64" for n in (28, 27, 26, 24, 17)] + ["manylinux2014_aarch64"],
    "macos-x86_64": ["macosx_11_0_x86_64"],
    "macos-arm64": ["macosx_11_0_arm64"],
}

#: Files of the repo that a running Space never reads.
LEFT_OUT_FOLDERS = (".claude-plugin/", ".github/", ".agents/plugins/", "brand/screenshots/", "infra/",
                    "install/tests/", "plugin/", "plugins/", "tests/")
LEFT_OUT_FILES = {
    ".dockerignore", ".env.example", ".gitattributes", ".gitignore", "Dockerfile", "cowork-api.sh",
    "cowork-update.sh", "install.sh", "pytest.ini", "requirements-dev.txt", "requirements.txt", "uninstall.sh",
    "install/build.py", "install/add-ui-for-test.sh", "install/clean-machine-test.sh",
    "install/requirements.in", "install/requirements.lock",
}

#: Parts of Python that Space never uses, below python/. A * stands for part of a name.
DEAD_WEIGHT = (
    "include", "share", "lib/pkgconfig", "lib/itcl*", "lib/tcl*", "lib/tk*", "lib/thread*", "lib/libtcl*", "lib/libtk*",
    "lib/python3.*/config-*", "lib/python3.*/ensurepip", "lib/python3.*/idlelib", "lib/python3.*/test",
    "lib/python3.*/tkinter", "lib/python3.*/turtledemo", "lib/python3.*/turtle.py",
    "lib/python3.*/lib-dynload/_tkinter*", "lib/python3.*/lib-dynload/_test*", "lib/python3.*/lib-dynload/_xxtest*",
    "lib/python3.*/site-packages/pip", "lib/python3.*/site-packages/pip-*", "lib/python3.*/site-packages/bin",
    "lib/python3.*/site-packages/*/tests",
)

COMMAND = """\
#!/bin/sh
# Runs the xo-space command on the Python in this folder, wherever the folder is.
file=$0
while [ -L "$file" ]; do
  link=$(readlink "$file")
  case $link in
    /*) file=$link ;;
    *) file=$(dirname "$file")/$link ;;
  esac
done
root=$(cd "$(dirname "$file")/.." && pwd -P) || exit 1
exec "$root/python/bin/python3" -I -B "$root/app/install/main.py" "$@"
"""

#: Both sh and Python: sh runs the lines between the quotes, Python reads them as one string.
SCRIPT = """\
#!/bin/sh
''':'
file=$0
while [ -L "$file" ]; do
  link=$(readlink "$file")
  case $link in
    /*) file=$link ;;
    *) file=$(dirname "$file")/$link ;;
  esac
done
exec "$(cd "$(dirname "$file")" && pwd -P)/python3" -I -B "$file" "$@"
' '''
import sys

from {module} import {function}

sys.exit({function}())
"""


class BuildFailed(Exception):
    """Something is wrong with the build; the message says what."""


def say(text: str) -> None:
    print(text, flush=True)


def this_platform() -> str:
    system = {"Linux": "linux", "Darwin": "macos"}.get(machine.system(), machine.system())
    cpu = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(machine.machine().lower())
    return f"{system}-{cpu}"


def sha256_of(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def sha256_of_files(folder: Path) -> str:
    """One checksum for a folder's files: it stays the same when a server packs them again."""
    names = sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file())
    listing = "".join(f"{sha256_of(folder / name)}  {name}\n" for name in names)
    return hashlib.sha256(listing.encode()).hexdigest()


def download(url: str, cache: Path, sha256: str | None = None) -> Path:
    """The file at ``url``, kept in ``cache``. With ``sha256``, a file that differs is refused."""
    if not url.startswith("https://"):
        raise BuildFailed(f"{url} is not an https address")
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / f"{hashlib.sha256(url.encode()).hexdigest()[:12]}-{url.rsplit('/', 1)[1].replace('%2B', '+')}"
    if path.exists() and (sha256 is None or sha256_of(path) == sha256):
        return path
    say(f"Downloading {url}")
    part = path.with_name(path.name + ".part")
    for attempt in (1, 2, 3):
        try:
            with urllib.request.urlopen(url, timeout=60) as answer, part.open("wb") as file:
                shutil.copyfileobj(answer, file)
            break
        except OSError as error:
            if attempt == 3:
                raise BuildFailed(f"{url} could not be downloaded: {error}") from error
            time.sleep(3 * attempt)
    if sha256 is not None and sha256_of(part) != sha256:
        raise BuildFailed(f"{url} has the checksum {sha256_of(part)}, not {sha256}")
    part.replace(path)
    return path


def unpack(archive: Path, folder: Path) -> None:
    with tarfile.open(archive) as tar:
        tar.extractall(folder, filter="data")


def is_left_out(name: str) -> bool:
    """Whether a file of the repo stays out of the download. ``name`` is its path from the repo's top."""
    if name in LEFT_OUT_FILES or name.startswith(LEFT_OUT_FOLDERS):
        return True
    return "/" not in name and name.endswith(".md")


def relocatable_script(entry: str) -> str:
    """The text of a command such as ``xo_launchpad.cli:main``, which runs on the Python beside it."""
    module, function = entry.split(":")
    if not re.fullmatch(r"[A-Za-z_][\w.]*", module) or not function.isidentifier():
        raise BuildFailed(f"{entry} does not name a function")
    return SCRIPT.format(module=module, function=function)


def write_program(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def repo_files() -> list[str]:
    """What git tracks, and what is new in install/ but not committed yet."""
    names: set[str] = set()
    for more in ([], ["--others", "--exclude-standard", "install"]):
        listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", *more], check=True, capture_output=True)
        names.update(listed.stdout.decode().split("\0"))
    return sorted(name for name in names if name and os.path.lexists(REPO / name))


def commit_time() -> int:
    """The time every packed file gets. It changes with each release, so browsers don't keep an old file."""
    shown = subprocess.run(["git", "-C", str(REPO), "log", "-1", "--format=%ct"], check=True, capture_output=True)
    return int(shown.stdout)


def python_command(root: Path, *words: str, cwd: Path | None = None) -> None:
    """Run the download's own Python, with nothing of this machine's settings or home folder."""
    with tempfile.TemporaryDirectory() as home:
        env = {"PATH": "/usr/bin:/bin", "HOME": home, "TMPDIR": home, "QUIRQ_STATE_ROOT": home + "/state",
               "PIP_CONFIG_FILE": os.devnull, "LANG": "C.UTF-8"}
        done = subprocess.run([str(root / "python/bin/python3"), "-I", *words], env=env, cwd=cwd or home)
    if done.returncode:
        raise BuildFailed(f"python {' '.join(words[:3])} failed")


def add_libraries(root: Path, platform: str) -> None:
    packages = next((root / "python/lib").glob("python3.*/site-packages"))
    # --no-deps: the lock already lists everything, except pysher, which add_source_package brings.
    python_command(root, "-m", "pip", "install", "--isolated", "--disable-pip-version-check", "--no-cache-dir", "-q",
                   "--require-hashes", "--only-binary", ":all:", "--no-deps", "--no-compile",
                   "--python-version", "3.14", "--implementation", "cp",
                   *(word for name in WHEEL_PLATFORMS[platform] for word in ("--platform", name)),
                   "--target", str(packages), "-r", str(HERE / "requirements.lock"))


def add_source_package(root: Path, package: dict, cache: Path) -> None:
    """Copy in a plain-Python package that has no ready-made file on PyPI."""
    packages = next((root / "python/lib").glob("python3.*/site-packages"))
    with tempfile.TemporaryDirectory() as scratch:
        unpack(download(package["url"], cache), Path(scratch))
        top = next(Path(scratch).iterdir())
        source = top / package["folder"]
        if sha256_of_files(source) != package["files_sha256"]:
            raise BuildFailed(f"{package['name']}: the files at {package['url']} are not the ones that were pinned")
        shutil.copytree(source, packages / source.name)
        info = packages / f"{package['name'].replace('-', '_')}-{package['version']}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {package['name']}\nVersion: {package['version']}\n")
        if (top / "LICENSE").is_file():
            shutil.copy(top / "LICENSE", info / "LICENSE")


def remove_dead_weight(python: Path) -> None:
    for pattern in DEAD_WEIGHT:
        for path in python.glob(pattern):
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
    # Every other command here has this build's folder in its first line.
    for path in (python / "bin").iterdir():
        if not re.fullmatch(r"python3?(\.\d+)?", path.name):
            path.unlink()
    for path in list(python.rglob("__pycache__")):
        shutil.rmtree(path)


def add_app(app: Path) -> None:
    for name in repo_files():
        if not is_left_out(name):
            (app / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, app / name, follow_symlinks=False)
    (app / ".env").write_text("# Left empty. Your settings are in ~/.quirq/settings/space.env.\n"
                              "# This file stops the search for a .env in the folders above.\n")


def add_ui(root: Path, cache: Path) -> None:
    """The built screens that ui-build.json names, in root/ui: one folder per build, and ``current`` with its name."""
    named = HERE / "ui-build.json"
    build = json.loads(named.read_text()) if named.is_file() else {}
    if not build.get("url") or not build.get("sha256"):
        say("NO UI: install/ui-build.json names no download yet, so this download has no web pages. XO_UI_DIR in "
            "~/.quirq/settings/space.env can point an install at a local build of xo-coworker.")
        return
    with tempfile.TemporaryDirectory() as scratch:
        unpack(download(build["url"], cache, build["sha256"]), Path(scratch))
        found = [path.parent for path in (Path(scratch), *Path(scratch).iterdir()) for path in path.glob(".build.json")]
        if len(found) != 1 or json.loads((found[0] / ".build.json").read_text())["version"] != build["version"]:
            raise BuildFailed(f"{build['url']} does not hold the UI's build {build['version']}")
        shutil.copytree(found[0], root / "ui" / build["version"])
    (root / "ui" / "current").write_text(build["version"] + "\n")


def pack(root: Path, archive: Path, mtime: int) -> None:
    """The folder as a .tar.gz. The same files always give the same bytes."""
    part = archive.with_name(archive.name + ".part")
    with part.open("wb") as raw, gzip.GzipFile("", "wb", 9, raw, mtime=0) as packed, \
            tarfile.open(fileobj=packed, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for path in [root, *sorted(root.rglob("*"))]:
            entry = tarfile.TarInfo(path.relative_to(root.parent).as_posix())
            entry.mtime = mtime
            if path.is_symlink():
                entry.type, entry.linkname = tarfile.SYMTYPE, os.readlink(path)
                tar.addfile(entry)
            elif path.is_dir():
                entry.type, entry.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(entry)
            else:
                status = path.stat()
                entry.size, entry.mode = status.st_size, 0o755 if status.st_mode & 0o100 else 0o644
                with path.open("rb") as file:
                    tar.addfile(entry, file)
    part.replace(archive)


def build(version: str, out: Path, platform: str, cache: Path) -> Path:
    pins = json.loads((HERE / "python-build.json").read_text())
    root = out / platform / "xo-space"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)

    python = pins["platforms"][platform]
    unpack(download(python["url"], cache, python["sha256"]), root)
    say("Installing the libraries")
    add_libraries(root, platform)
    for package in pins["source_packages"]:
        add_source_package(root, package, cache)
    remove_dead_weight(root / "python")
    for package in pins["source_packages"]:
        if "command" in package:
            name, entry = package["command"].split(" = ")
            write_program(root / "python/bin" / name, relocatable_script(entry))

    say("Adding Space")
    add_app(root / "app")
    add_ui(root, cache)
    write_program(root / "bin/xo-space", COMMAND)
    (root / "VERSION").write_text(version + "\n")

    # The folder is never edited, so Python need not check its compiled files against the sources.
    python_command(root, "-m", "compileall", "-q", "--invalidation-mode", "unchecked-hash", "-s", str(root),
                   str(root / "python/lib"), str(root / "app"))
    python_command(root, "-B", "-c", "import ssl, sqlite3, fastapi, uvicorn, httpx, websockets, watchfiles, yaml, PIL.Image, "
                                     "multipart, tzdata, dotenv, pysher, composio, xo_launchpad")
    for package in pins["source_packages"]:
        if "command" in package:
            subprocess.run([str(root / "python/bin" / package["name"]), "--help"], check=True, stdout=subprocess.DEVNULL)

    say("Packing")
    archive = out / f"xo-space-{platform}.tar.gz"
    pack(root, archive, commit_time())
    unpacked = sum(path.lstat().st_size for path in root.rglob("*") if not path.is_dir())
    say(f"{archive}: {archive.stat().st_size / 1e6:.1f} MB, {unpacked / 1e6:.1f} MB unpacked")
    return archive


def write_release(folder: Path, version: str) -> dict:
    """release.json and SHA256SUMS for the downloads in ``folder``."""
    files = {}
    for platform in PLATFORMS:
        path = folder / f"xo-space-{platform}.tar.gz"
        if path.is_file():
            files[platform] = {"name": path.name, "sha256": sha256_of(path), "size": path.stat().st_size}
    if not files:
        raise BuildFailed(f"{folder} has no xo-space-<platform>.tar.gz")
    release = {"version": version, "files": files}
    (folder / "release.json").write_text(json.dumps(release, indent=2) + "\n")
    (folder / "SHA256SUMS").write_text("".join(f"{file['sha256']}  {file['name']}\n" for file in files.values()))
    return release


def main() -> int:
    parser = argparse.ArgumentParser(description="Build one download of XO Space, or write the release files.")
    parser.add_argument("--version", required=True)
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--out", type=Path, help="build a download into this folder")
    where.add_argument("--release", type=Path, help="write release.json and SHA256SUMS for the downloads in this folder")
    parser.add_argument("--platform", choices=PLATFORMS, help="default: this machine's")
    parser.add_argument("--cache", type=Path, help="keeps what was downloaded; default: OUT/cache")
    options = parser.parse_args()
    try:
        if not VERSION_RE.fullmatch(options.version):
            raise BuildFailed(f"{options.version} is not a version such as 2.4.0")
        if options.release:
            release = write_release(options.release.resolve(), options.version)
            say(f"release.json and SHA256SUMS written for {', '.join(release['files'])}")
        else:
            platform = options.platform or this_platform()
            if platform not in PLATFORMS:
                raise BuildFailed(f"there is no download for {platform}")
            out = options.out.resolve()
            build(options.version, out, platform, (options.cache or out / "cache").resolve())
    except (BuildFailed, OSError, subprocess.CalledProcessError) as error:
        print(f"Build failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
