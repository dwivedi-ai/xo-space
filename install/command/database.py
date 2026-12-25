"""The database is copied before every change of version, and put back when the older version comes back.

An older Space refuses a database that a newer one has changed, so without the copy there is no way back."""

from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from command.places import Places, Problem, read_json, write_json

KEEP = 2


def format_of(database: Path) -> int | None:
    """The number of the database's format; None when there is no database."""
    if not database.exists():
        return None
    try:
        with contextlib.closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=10)) as db:
            return db.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as exc:
        raise Problem(f"The database {database} can't be read ({exc}).") from exc


def back_up(places: Places, version: str) -> Path:
    """Copy the database as ``version`` leaves it. Space is stopped by now. Returns the copy's folder."""
    source = places.database
    folder = places.backups / f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{version}"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    number = format_of(source)
    try:
        if number is not None:
            size = sum(f.stat().st_size for f in source.parent.glob("xo.db*"))
            free = shutil.disk_usage(folder).free
            if free < size * 1.2 + 50 * 2**20:
                raise Problem(f"Not enough free disk space to back up the database: it is {size // 2**20} MB, and "
                              f"{free // 2**20} MB are free.")
            copy = folder / "xo.db"
            with contextlib.closing(sqlite3.connect(source, timeout=10)) as old, \
                    contextlib.closing(sqlite3.connect(copy)) as new:
                old.backup(new)
                new.execute("PRAGMA journal_mode=DELETE")
                if (said := new.execute("PRAGMA quick_check").fetchone()[0]) != "ok":
                    raise Problem(f"The database's backup isn't whole ({said}).")
            os.chmod(copy, 0o600)
        write_json(folder / "about.json", {"version": version, "format": number})
    except BaseException as exc:
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(exc, (sqlite3.Error, OSError)):
            raise Problem(f"The database couldn't be backed up ({exc}).") from exc
        raise
    return folder


def about(backup: Path) -> dict[str, Any]:
    return read_json(backup / "about.json")


def newest(places: Places, version: str) -> Path | None:
    """The last backup made when ``version`` was in use."""
    found = [f for f in sorted(places.backups.glob("*")) if about(f).get("version") == version]
    return found[-1] if found else None


def put_back(places: Places, backup: Path, again: bool = False) -> None:
    """Make the backup the database again. The one it replaces is kept beside the backup, not deleted.

    ``again``: an earlier try was cut off somewhere in here, so what it has moved aside already stays there."""
    database, copy = places.database, backup / "xo.db"
    if not about(backup) or (about(backup).get("format") is not None and not copy.exists()):
        raise Problem(f"The backup in {backup} isn't complete.")
    database.parent.mkdir(parents=True, exist_ok=True)
    ready = database.with_name(".xo.db.restoring")
    if copy.exists():
        shutil.copyfile(copy, ready)                    # may fail on a full disk: before anything is moved
        os.chmod(ready, 0o600)
        _on_disk(ready)
    aside = backup / "replaced"
    if aside.exists() and not again:
        os.rename(aside, backup / f"replaced-{time.time_ns()}")
    aside.mkdir(mode=0o700, exist_ok=True)
    moved = (aside / "xo.db").exists()                  # the database goes last, so then all of it was moved
    for name in ("xo.db-wal", "xo.db-shm", "xo.db"):
        if (part := database.with_name(name)).exists():
            part.unlink() if moved else shutil.move(part, aside / name)
    if copy.exists():
        os.replace(ready, database)
    _on_disk(aside)
    _on_disk(database.parent)


def _on_disk(path: Path) -> None:
    """Wait until the file, or a folder's list of files, would survive a power cut."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prune(places: Places, version: str | None) -> None:
    """Keep the last two backups, and the one a rollback to ``version`` needs."""
    needed = newest(places, version) if version else None
    for old in sorted(f for f in places.backups.glob("*") if f.is_dir())[:-KEEP]:
        if old != needed:
            shutil.rmtree(old, ignore_errors=True)
