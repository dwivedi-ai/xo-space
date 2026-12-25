"""Finding, downloading, checking and unpacking a release. The layout is described in install/README.md."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, BinaryIO

from command.places import OWN_ROOT, Places, Problem, version_of

BASE = "https://github.com/quirq-ai/xo-space/releases"
#: What a new version needs on disk while it is unpacked beside the old one.
ROOM_BYTES = 700 * 1024 * 1024
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")
_LOCAL = ("localhost", "127.0.0.1", "::1")


def platform_name() -> str:
    system = {"linux": "linux", "darwin": "macos"}.get(sys.platform)
    machine = platform.machine().lower()
    chip = "x86_64" if machine in ("x86_64", "amd64") else "arm64" if machine in ("arm64", "aarch64") else None
    if system is None or chip is None:
        raise Problem(f"There is no XO Space download for {sys.platform} on {machine}.")
    return f"{system}-{chip}"


def order(version: str) -> tuple:
    """For comparing versions: 2.4.0-rc.1 comes before 2.4.0."""
    main, _, extra = version.partition("-")
    parts = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in extra.split(".")) if extra else ()
    return tuple(int(n) if n.isdigit() else 0 for n in main.split(".")), not extra, parts


def _safe(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOCAL)


class _NoDowngrade(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _safe(newurl):
            raise urllib.error.URLError(f"it sent the download on to an address that isn't https ({newurl})")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _certificates() -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not context.cert_store_stats()["x509_ca"]:
        with contextlib.suppress(ImportError):
            import certifi                              # comes with the bundled libraries
            context.load_verify_locations(certifi.where())
    return context


def _open(name: str, where: str) -> BinaryIO:
    base = (os.environ.get("XO_SPACE_RELEASES") or BASE).rstrip("/")
    if base.startswith(("/", "file://")):
        path = Path(urllib.parse.unquote(base.removeprefix("file://"))) / where / name
        try:
            return open(path, "rb")
        except OSError as exc:
            raise Problem(f"The release file {path} can't be read ({exc.strerror}).") from exc
    url = f"{base}/{where}/{name}"
    if not _safe(url):
        raise Problem(f"XO_SPACE_RELEASES has to be an https address or a folder, not {base}")
    opener = urllib.request.build_opener(_NoDowngrade, urllib.request.HTTPSHandler(context=_certificates()))
    try:
        return opener.open(urllib.request.Request(url, headers={"User-Agent": "xo-space"}), timeout=30)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise Problem(f"There is no such release ({url}).") from exc
        raise Problem(f"The download address answered with error {exc.code} ({url}). Try again later.") from exc
    except OSError as exc:
        raise Problem(f"Couldn't reach {url} ({getattr(exc, 'reason', exc)}). Check the internet connection and "
                      "try again.") from exc


def _where(version: str | None) -> str:
    return f"download/v{version}" if version else "latest/download"


def look(version: str | None = None) -> dict[str, Any]:
    """{"version", "name", "sha256", "size", "where"} of the newest release, or of ``version``, for this machine."""
    if version and not _VERSION.fullmatch(version):
        raise Problem(f"{version!r} isn't a version. A version looks like 2.4.0.")
    try:
        with _open("release.json", _where(version)) as stream:
            release = json.loads(stream.read(1024 * 1024))
        file = release["files"].get(platform_name())
        found = str(release["version"])
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
        raise Problem(f"The release's description can't be read ({exc}).") from exc
    if file is None:
        raise Problem(f"Version {found} has no download for {platform_name()}.")
    if not _VERSION.fullmatch(found) or not re.fullmatch(r"[0-9a-f]{64}", str(file.get("sha256"))) \
            or not re.fullmatch(r"[A-Za-z0-9._-]+", str(file.get("name"))):
        raise Problem("The release's description isn't valid.")
    # From here on the exact release, so a newer one published in this minute doesn't mix with it.
    return {"version": found, "name": file["name"], "sha256": file["sha256"], "size": int(file.get("size") or 0),
            "where": _where(found)}


def room(folder: Path, needed: int = ROOM_BYTES) -> None:
    free = shutil.disk_usage(folder).free
    if free < needed:
        raise Problem(f"Not enough free disk space in {folder}: {needed // 2**20} MB are needed, "
                      f"{free // 2**20} MB are free.")


@contextlib.contextmanager
def fetched(places: Places, release: dict[str, Any]):
    """The release, downloaded, checked and unpacked beside the installed versions; removed again if not taken."""
    places.versions.mkdir(parents=True, exist_ok=True)
    room(places.programs)
    folder = Path(tempfile.mkdtemp(prefix=".new.", dir=places.programs))
    try:
        archive = folder / release["name"]
        digest = hashlib.sha256()
        try:
            with _open(release["name"], release["where"]) as source, open(archive, "wb") as target:
                while block := source.read(1024 * 1024):
                    digest.update(block)
                    target.write(block)
        except OSError as exc:
            raise Problem(f"The download broke off ({exc}). Nothing was changed; try again.") from exc
        if digest.hexdigest() != release["sha256"]:
            raise Problem("The download isn't the file that was released (its checksum differs). Nothing was "
                          "changed; try again.")
        try:
            with tarfile.open(archive) as packed:
                packed.extractall(folder, filter="data")
        except (tarfile.TarError, OSError) as exc:
            raise Problem(f"The download can't be unpacked ({exc}). Nothing was changed.") from exc
        archive.unlink()
        yield folder / "xo-space"
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def take(places: Places, unpacked: Path) -> str:
    """Move an unpacked download into versions/ after it showed that it runs here; its version."""
    version = version_of(unpacked)
    if not version or not _VERSION.fullmatch(version):
        raise Problem(f"{unpacked} isn't an XO Space download.")
    try:
        said = subprocess.run([str(unpacked / "bin" / "xo-space"), "--version"], capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL)
        works, why = said.returncode == 0 and version in said.stdout, (said.stderr or said.stdout).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        works, why = False, str(exc)
    if not works:
        raise Problem(f"Version {version} doesn't run on this machine: {why or 'it said nothing'}")
    target = places.versions / version
    places.versions.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if places.current.exists() and places.current.resolve() == target.resolve():
            return version                              # in use: never replaced under a running Space
        shutil.rmtree(target)
    os.rename(unpacked, target)
    return version


def use(places: Places, version: str) -> None:
    """Point ``current`` at ``version``, in one step."""
    new = places.programs / f".current.{os.getpid()}"
    new.unlink(missing_ok=True)
    new.symlink_to(Path("versions") / version)
    os.replace(new, places.current)


def kept(places: Places) -> list[str]:
    """The versions on disk, newest first."""
    found = [f.name for f in places.versions.glob("*") if version_of(f) == f.name] if places.versions.is_dir() else []
    return sorted(found, key=order, reverse=True)


def older(places: Places) -> str | None:
    """The version a rollback goes to: the newest one on disk that is older than the one in use."""
    now = places.version()
    return next((v for v in kept(places) if now and order(v) < order(now)), None)


def prune(places: Places) -> None:
    """Keep the version in use and the one a rollback goes to."""
    keep = {places.version(), older(places), OWN_ROOT.name}       # and the one this command runs from
    for version in kept(places):
        if version not in keep:
            shutil.rmtree(places.versions / version, ignore_errors=True)
    for left in places.programs.glob(".new.*"):
        shutil.rmtree(left, ignore_errors=True)
