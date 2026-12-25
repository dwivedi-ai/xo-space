from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.storage import paths as local_state
from services.storage import flock
from services.cowork_agent.visualizer.ingest.jsonl_tail import OffsetStore


class LocalStateTests(unittest.TestCase):
    def test_quirq_root_can_be_explicitly_mounted(self) -> None:
        with patch.dict(os.environ, {"QUIRQ_STATE_ROOT": "/mounted/quirq"}):
            self.assertEqual(
                local_state.quirq_state_dir(),
                Path("/mounted/quirq"),
            )

    def test_jsonl_offsets_migrate_to_quirq_on_flush(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            new_file = root / ".quirq" / "projects" / "offsets.json"
            legacy_file = root / ".xo-cowork" / "watcher" / "offsets.json"
            native_log = Path("/runtime/sessions/session.jsonl")
            legacy_file.parent.mkdir(parents=True)
            legacy_file.write_text(
                json.dumps({
                    "version": 1,
                    "offsets": {
                        str(native_log): {"offset": 42, "inode": 7},
                    },
                }),
                encoding="utf-8",
            )

            store = OffsetStore(new_file, legacy_store_path=legacy_file)
            self.assertEqual(store.get(native_log), (42, 7))
            store.flush()

            migrated = json.loads(new_file.read_text(encoding="utf-8"))
            self.assertEqual(migrated["offsets"][str(native_log)], {
                "offset": 42,
                "inode": 7,
            })

    def test_shared_file_locks_live_under_quirq(self) -> None:
        """Lock sentinels never land in ``.xo/``.

        Both locked files are checked: ``sessions-augment.json``, which
        the watcher tick and the todos API both write, and
        ``todos.json``, which the API owns but several concurrent
        requests can reach at once.
        """
        locks_root = Path("/machine/.quirq/.locks")
        for data_path in (
            Path("/projects/demo/.xo/sessions/sessions-augment.json"),
            Path("/projects/demo/.xo/todos.json"),
        ):
            with patch.object(flock, "locks_dir", return_value=locks_root):
                lock_path = flock._lock_path_for(data_path)
            self.assertEqual(lock_path.parent, locks_root)
            self.assertTrue(lock_path.name.startswith(data_path.name + "."))


if __name__ == "__main__":
    unittest.main()
