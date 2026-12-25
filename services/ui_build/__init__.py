"""The UI Space serves at ``/``: xo-coworker's built files.

They are never in this repo. ``install/ui-build.json`` names the one build
this version of Space goes with (its version, commit, download and
checksum), and :func:`install` fetches it into ``<state root>/cache/ui/``.
``XO_UI_DIR`` points Space at a local build instead: xo-coworker's folder,
its ``dist/``, or one build in it.

A builds folder has xo-coworker's own ``dist/`` layout: one folder per build,
named by its version, and ``current``, a file with the version served now
and, on a second line, the one before it, so a page that was open during an
update still finds its files. Each build lists its public files in
``.build.json``; nothing else in the folder is ever served.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from services.storage.layout import cache_dir

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST = REPO_ROOT / "install" / "ui-build.json"
#: Points Space at a local build.
DIR_ENV = "XO_UI_DIR"
_VERSION = re.compile(r"[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class UiBuildError(RuntimeError):
    """The UI's build can't be used or installed; the message says why."""


@dataclass(frozen=True)
class NamedBuild:
    """What ``install/ui-build.json`` names. Without ``url`` there is nothing to download yet."""

    version: str
    commit: str
    url: str | None
    sha256: str | None


@dataclass(frozen=True)
class Build:
    version: str
    folder: Path
    files: frozenset[str]


def named(manifest: Path | None = None) -> NamedBuild | None:
    """The build this version of Space goes with, or None without a usable manifest."""
    try:
        data = json.loads((manifest or MANIFEST).read_text(encoding="utf-8"))
        version, commit, url, sha256 = (data.get(key) for key in ("version", "commit", "url", "sha256"))
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        return None
    if not (isinstance(url, str) and url.startswith("https://")
            and isinstance(sha256, str) and _SHA256.fullmatch(sha256)):
        url = sha256 = None         # a download without its checksum is no download
    return NamedBuild(version, commit if isinstance(commit, str) else "", url, sha256)


def builds_dir() -> Path:
    """Where :func:`services.ui_build.install.install` puts downloaded builds."""
    return cache_dir() / "ui"


def folder() -> Path:
    """The folder the UI is served from: ``XO_UI_DIR``, else the downloaded builds."""
    local = os.environ.get(DIR_ENV, "").strip()
    if not local:
        return builds_dir()
    path = Path(local).expanduser()
    return path / "dist" if (path / "dist" / "current").is_file() else path


def read_build(path: Path) -> Build:
    """The build in ``path``, checked against its own list. Raises :class:`UiBuildError`."""
    try:
        data = json.loads((path / ".build.json").read_text(encoding="utf-8"))
        version, files = data["version"], frozenset(data["files"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UiBuildError(f"{path} isn't a build of xo-coworker ({type(exc).__name__} reading .build.json).") from exc
    if not isinstance(version, str) or not _VERSION.fullmatch(version) or "index.html" not in files:
        raise UiBuildError(f"{path}/.build.json has no version or lists no index.html.")
    for name in files:
        # A listed name is served as it stands, so it may not lead out of the folder or to a hidden file.
        if not isinstance(name, str) or "\\" in name or any(not part or part.startswith(".")
                                                            for part in name.split("/")):
            raise UiBuildError(f"{path}/.build.json lists a file that may not be served: {name!r}.")
    return Build(version, path, files)


def selected(source: Path) -> list[Build]:
    """The builds ``source`` offers, the one to serve first. Raises :class:`UiBuildError`."""
    if (source / ".build.json").is_file():
        return [read_build(source)]
    try:
        versions = (source / "current").read_text(encoding="ascii").split()
    except (OSError, UnicodeDecodeError) as exc:
        raise UiBuildError(f"There is no build of the UI in {source}.") from exc
    if not versions or any(not _VERSION.fullmatch(version) for version in versions):
        raise UiBuildError(f"{source}/current doesn't name a build.")
    found = [read_build(source / versions[0])]
    for version in versions[1:2]:
        try:
            found.append(read_build(source / version))
        except UiBuildError:
            pass                    # the one before is a courtesy to open pages
    if any(build.folder.name != build.version for build in found):
        raise UiBuildError(f"A build in {source} isn't in the folder of its version.")
    return found


def installed_version() -> str | None:
    """The version of the downloaded build served now (not of ``XO_UI_DIR``'s), or None."""
    try:
        return selected(builds_dir())[0].version
    except UiBuildError:
        return None
