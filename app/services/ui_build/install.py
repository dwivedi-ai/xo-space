"""Download the build ``install/ui-build.json`` names, check it, and serve it from then on.

The download is a ``.tar.gz`` holding one build: its files and
``.build.json``, at the top or in a single folder. It is unpacked beside the
other builds and moved into place in one step, so a stopped download leaves
the UI as it was.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import tarfile
import tempfile
from pathlib import Path

import httpx

from app.services import ui_build
from app.services.ui_build import NamedBuild, UiBuildError

_MAX_DOWNLOAD = 100 * (1 << 20)
_MAX_UNPACKED = 400 * (1 << 20)
_TIMEOUT = httpx.Timeout(30.0, read=60.0)


def _download(build: NamedBuild, target: Path) -> None:
    digest, size = hashlib.sha256(), 0
    try:
        with httpx.stream("GET", build.url, follow_redirects=True, timeout=_TIMEOUT) as answer, target.open("wb") as out:
            answer.raise_for_status()
            if answer.url.scheme != "https":
                raise UiBuildError("The UI's download led away from https, so it was refused.")
            for chunk in answer.iter_bytes():
                size += len(chunk)
                if size > _MAX_DOWNLOAD:
                    raise UiBuildError("The UI's download is larger than any build should be, so it was refused.")
                digest.update(chunk)
                out.write(chunk)
    except (httpx.HTTPError, OSError) as exc:
        raise UiBuildError(f"Couldn't download the UI from {build.url} ({type(exc).__name__}). "
                           "Check the internet connection and the free space, then try again.") from exc
    if digest.hexdigest() != build.sha256:
        raise UiBuildError("The UI's download doesn't match its checksum, so it wasn't installed.")


def _unpack(archive: Path, into: Path) -> Path:
    """Unpack and return the folder that holds the build."""
    try:
        with tarfile.open(archive, "r:gz") as tar:
            total = 0
            for member in tar:
                total += member.size
                if total > _MAX_UNPACKED:
                    raise UiBuildError("The UI's download unpacks to more than any build should hold.")
                tar.extract(member, into, filter="data")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise UiBuildError(f"The UI's download couldn't be unpacked ({type(exc).__name__}).") from exc
    if (into / ".build.json").is_file():
        return into
    inside = [path for path in into.iterdir() if path.is_dir()]
    if len(inside) == 1 and (inside[0] / ".build.json").is_file():
        return inside[0]
    raise UiBuildError("The UI's download holds no build.")


def _select(home: Path, version: str) -> None:
    """Serve ``version`` from now on, keep the one before it, drop older ones."""
    before = ui_build.installed_version()
    keep = [version] + ([before] if before and before != version else [])
    pointer = home / ".current.tmp"
    pointer.write_text("\n".join(keep) + "\n", encoding="ascii")
    os.replace(pointer, home / "current")
    for old in home.iterdir():
        if old.is_dir() and old.name not in keep and not old.name.startswith("."):
            shutil.rmtree(old, ignore_errors=True)


def install(build: NamedBuild | None = None) -> str:
    """Make the named build the one served; its version. Does nothing when it
    already is. Raises :class:`UiBuildError`."""
    build = build or ui_build.named()
    if build is None:
        raise UiBuildError(f"{ui_build.MANIFEST} doesn't name a build of the UI.")
    if ui_build.installed_version() == build.version:
        return build.version
    if build.url is None:
        raise UiBuildError(f"The UI's build {build.version} has no download yet. Build xo-coworker and point "
                           f"{ui_build.DIR_ENV} at its folder.")
    home = ui_build.builds_dir()
    home.mkdir(parents=True, exist_ok=True)
    with (home / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)        # the installer and a starting Space may both be here
        if ui_build.installed_version() == build.version:
            return build.version
        target = home / build.version
        with tempfile.TemporaryDirectory(dir=home, prefix=".new-") as scratch:
            archive, unpacked = Path(scratch) / "ui.tar.gz", Path(scratch) / "build"
            unpacked.mkdir()
            _download(build, archive)
            found = ui_build.read_build(_unpack(archive, unpacked))
            if found.version != build.version:
                raise UiBuildError(f"The UI's download is build {found.version}, not {build.version}.")
            missing = [name for name in found.files if not (found.folder / name).is_file()]
            if missing:
                raise UiBuildError(f"The UI's download lacks {len(missing)} of its files, such as {min(missing)}.")
            shutil.rmtree(target, ignore_errors=True)       # an incomplete one from an older run
            os.replace(found.folder, target)
        _select(home, build.version)
    return build.version
