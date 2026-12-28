"""The copy of the store made before a build changes its schema.

An older build refuses a store a newer one has migrated, so going back needs
the store as it was. ``before_upgrade`` copies it whole, checks the copy, and
only then lets the migration start; without room for the copy the upgrade is
refused and the store stays as it is.

The copies are ``engine/backups/xo.db.schema-<version>.<UTC time>``, readable
by their owner only. The newest ``KEPT`` stay, none longer than ``KEPT_S``:
they hold what the person may since have deleted.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

KEPT = 2
KEPT_S = 14 * 24 * 3600
#: Free space asked for: the copy and the migration's own write-ahead log can
#: each be as large as the store, and this much is left for everything else.
SPARE_BYTES = 64 * 1024 * 1024


class BackupFailed(Exception):
    """No checked copy was made; the store wasn't changed."""


def folder(store: Path) -> Path:
    return store.parent / "backups"


def before_upgrade(conn: sqlite3.Connection, store: Path, version: int) -> Path:
    """Copy the open ``store`` (schema ``version``) and return the copy's path."""
    kept = folder(store)
    size = conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0]
    try:
        kept.mkdir(mode=0o700, exist_ok=True)
        for unfinished in kept.glob(f"{store.name}.*.part*"):
            unfinished.unlink(missing_ok=True)
        needed, free = 2 * size + SPARE_BYTES, shutil.disk_usage(kept).free
        if free < needed:
            raise BackupFailed(f"it needs {_mb(needed)} MB of free disk space in {kept}, and there are {_mb(free)} MB")
        made = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        copy = kept / f"{store.name}.schema-{version}.{made}"
        part = copy.with_name(copy.name + ".part")
        os.close(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        try:
            _copy(conn, part)
            _check(conn, part, version)
            os.replace(part, copy)
        finally:
            part.unlink(missing_ok=True)
    except (OSError, sqlite3.OperationalError) as exc:      # a damaged store raises DatabaseError: the caller's to say
        raise BackupFailed(str(exc)) from exc
    tidy(store)
    return copy


def tidy(store: Path, *, now: float | None = None) -> None:
    """Remove the copies beyond the newest ``KEPT`` and those older than ``KEPT_S``."""
    now = time.time() if now is None else now
    copies = sorted((p for p in folder(store).glob(f"{store.name}.schema-*") if not p.name.endswith(".part")),
                    key=lambda p: p.name.rsplit(".", 1)[-1], reverse=True)
    for place, copy in enumerate(copies):
        try:
            if place >= KEPT or now - copy.stat().st_mtime > KEPT_S:
                copy.unlink()
        except OSError as exc:
            log.warning("storm store: the old copy %s couldn't be removed: %s", copy, exc)


def _copy(conn: sqlite3.Connection, part: Path) -> None:
    target = sqlite3.connect(part)
    try:
        conn.backup(target)
        # One file: a copy in write-ahead mode would need two more beside it to be read.
        target.execute("PRAGMA journal_mode=DELETE")
    finally:
        target.close()
    handle = os.open(part, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _check(conn: sqlite3.Connection, part: Path, version: int) -> None:
    copy = sqlite3.connect(f"{part.resolve().as_uri()}?mode=ro", uri=True)
    try:
        if copy.execute("PRAGMA user_version").fetchone()[0] != version or _rows(copy) != _rows(conn):
            raise BackupFailed("the copy differs from the store")
        # A store that is itself damaged is copied as it is: the migration's own check refuses it.
        if (found := _finding(copy)) != "ok" and _finding(conn) == "ok":
            raise BackupFailed(f"the copy is damaged ({found})")
    finally:
        copy.close()


def _finding(conn: sqlite3.Connection) -> str:
    return conn.execute("PRAGMA quick_check(1)").fetchone()[0]


def _rows(conn: sqlite3.Connection) -> dict[str, int]:
    names = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    return {name: conn.execute('SELECT count(*) FROM "{}"'.format(name.replace('"', '""'))).fetchone()[0]
            for name in names}


def _mb(size: int) -> int:
    return -(-size // (1024 * 1024))
