"""The copy of the store made before its schema changes (store/backup.py)."""

from __future__ import annotations

import multiprocessing
import os
import signal
import sqlite3
import stat
import time
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from app.db import SCHEMA_VERSION, Store, StoreFailed, StoreRefused, backup, connection as db, migrations
from tests.services.engine.test_store import V1_SAMPLE, _Temp, digest, load_sample
from tests.services.engine.test_store_migrations import row_counts

Usage = namedtuple("Usage", "total used free")


def _die_during(step: str, path: str) -> None:
    """Open the store and get killed, as by a power cut, in ``step``."""
    import asyncio
    module, name = (backup, "_check") if step == "copy" else (migrations, "_findings")
    setattr(module, name, lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL))
    asyncio.run(Store.open(Path(path)))


class BackupTests(_Temp):
    def setUp(self) -> None:
        super().setUp()
        self.db.parent.mkdir(exist_ok=True)
        load_sample(self.db, V1_SAMPLE)
        self.rows = row_counts(self.db)

    def copies(self) -> list[Path]:
        return sorted(backup.folder(self.db).iterdir()) if backup.folder(self.db).exists() else []

    def version(self, path: Path) -> int:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        self.addCleanup(conn.close)
        return conn.execute("PRAGMA user_version").fetchone()[0]

    async def test_an_upgrade_leaves_one_whole_copy_of_the_store_as_it_was(self) -> None:
        await (await Store.open(self.db)).close()
        (copy,) = self.copies()
        self.assertRegex(copy.name, r"^xo\.db\.schema-1\.\d{8}T\d{12}Z$")
        self.assertEqual((self.version(copy), self.version(self.db)), (1, SCHEMA_VERSION))
        self.assertEqual(row_counts(copy), self.rows)
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(copy.parent.stat().st_mode), 0o700)
        await (await Store.open(self.db)).close()               # already this build's: nothing to copy
        self.assertEqual(self.copies(), [copy])

    async def test_the_copy_put_back_opens_again(self) -> None:
        await (await Store.open(self.db)).close()
        (copy,) = self.copies()
        os.replace(copy, self.db)
        self.assertEqual((self.version(self.db), row_counts(self.db)), (1, self.rows))
        await (await Store.open(self.db)).close()
        self.assertEqual(self.version(self.db), SCHEMA_VERSION)

    async def test_a_new_store_is_not_copied(self) -> None:
        new = self.dir / "new" / "xo.db"
        await (await Store.open(new)).close()
        self.assertFalse(backup.folder(new).exists())

    async def test_without_room_for_the_copy_the_store_stays_as_it_is(self) -> None:
        before = digest(self.db)
        with patch.object(backup.shutil, "disk_usage", return_value=Usage(10**12, 10**12, backup.SPARE_BYTES)):
            with self.assertRaises(StoreFailed) as caught:
                await Store.open(self.db)
        self.assertIn("MB of free disk space", caught.exception.message)
        self.assertIn("Nothing in the store was changed", caught.exception.message)
        self.assertEqual((self.version(self.db), row_counts(self.db)), (1, self.rows))
        self.assertEqual(self.copies(), [])
        self.assertTrue(before)

    async def test_a_disk_that_fills_up_during_the_copy_leaves_no_part_of_it(self) -> None:
        with patch.object(backup, "_copy", side_effect=sqlite3.OperationalError("database or disk is full")):
            with self.assertRaises(StoreFailed) as caught:
                await Store.open(self.db)
        self.assertIn("database or disk is full", caught.exception.message)
        self.assertEqual((self.version(self.db), self.copies()), (1, []))

    async def test_a_copy_that_differs_from_the_store_stops_the_upgrade(self) -> None:
        def short(conn, part):
            real(conn, part)
            other = sqlite3.connect(part)
            other.execute("DELETE FROM events WHERE seq = (SELECT max(seq) FROM events)")
            other.commit()
            other.close()
        real = backup._copy
        with patch.object(backup, "_copy", short), self.assertRaises(StoreFailed) as caught:
            await Store.open(self.db)
        self.assertIn("the copy differs from the store", caught.exception.message)
        self.assertEqual((self.version(self.db), self.copies()), (1, []))

    async def test_a_failed_upgrade_keeps_no_copy_of_the_unchanged_store(self) -> None:
        with patch.object(migrations, "_findings", side_effect=ValueError("a bug")), \
                self.assertLogs(db.__name__, "ERROR"), self.assertRaises(StoreRefused):
            await Store.open(self.db)
        self.assertEqual((self.version(self.db), self.copies()), (1, []))

    async def test_killed_during_the_copy_or_the_upgrade_the_next_start_finishes(self) -> None:
        for step, left in (("copy", ".part"), ("upgrade", "Z")):
            with self.subTest(step):
                child = multiprocessing.get_context("fork").Process(target=_die_during, args=(step, str(self.db)))
                child.start()
                child.join(30)
                self.assertEqual(child.exitcode, -signal.SIGKILL)
                self.assertEqual((self.version(self.db), row_counts(self.db)), (1, self.rows))
                self.assertTrue(self.copies()[-1].name.endswith(left), self.copies())
        await (await Store.open(self.db)).close()
        self.assertEqual(self.version(self.db), SCHEMA_VERSION)
        self.assertEqual([p.name for p in self.copies() if ".part" in p.name], [])
        self.assertEqual(len(self.copies()), 2)
        for copy in self.copies():
            self.assertEqual((self.version(copy), row_counts(copy)), (1, self.rows))

    async def test_the_newest_two_stay_and_none_older_than_fourteen_days(self) -> None:
        kept = backup.folder(self.db)
        kept.mkdir()
        for day in range(1, 5):
            (kept / f"xo.db.schema-{day}.2026010{day}T000000000000Z").write_bytes(b"x")
        (kept / "notes.txt").write_text("not ours")
        backup.tidy(self.db)
        self.assertEqual([p.name[:15] for p in self.copies()], ["notes.txt", "xo.db.schema-3.", "xo.db.schema-4."])
        old = time.time() - backup.KEPT_S - 60
        os.utime(self.copies()[1], (old, old))
        backup.tidy(self.db)
        self.assertEqual([p.name[:15] for p in self.copies()], ["notes.txt", "xo.db.schema-4."])


del _Temp       # its own tests, if any, run where it is defined
