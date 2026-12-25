"""A file preview addresses a file by project and relative path, and never reads outside the project."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.cowork_agent.project_layout import read_project_file


class ProjectFilePreviewTests(unittest.TestCase):
    def test_file_preview_reads_are_bounded_and_scoped_to_the_project(self) -> None:
        """The preview read addresses a file by project + relative path and
        refuses any path, or link, that leads out of the project."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "demo"
            project.mkdir()
            (project / "notes.md").write_text("inside\n", encoding="utf-8")
            (root / "secret.txt").write_text("outside\n", encoding="utf-8")
            (project / "link.md").symlink_to(root / "secret.txt")
            with patch.dict(os.environ, {"XO_PROJECTS_ROOT": str(root)}):
                self.assertEqual(read_project_file("demo", "notes.md", max_bytes=100)["content"], "inside\n")
                short = read_project_file("demo", "notes.md", max_bytes=3)
                self.assertEqual((short["content"], short["truncated"]), ("ins", True))
                for bad in ("../secret.txt", "a/../../secret.txt", "/etc/passwd", "link.md", "", "a\x00b"):
                    with self.subTest(bad=bad), self.assertRaises(ValueError):
                        read_project_file("demo", bad, max_bytes=100)


if __name__ == "__main__":
    unittest.main()
