"""``app/core/paths.py``: the one place that says where files are."""

import re
import subprocess
import sys
import unittest
from pathlib import Path

from app.core import paths

ROOT = Path(__file__).resolve().parents[1]

#: Finds the shared modules before it can ask ``app/core/paths.py``: it also runs as a file.
_OWN_BOOTSTRAP = {"services/launchpad/launchpad.py"}


class PathsTest(unittest.TestCase):
    def test_every_file_of_the_program_it_names_is_there(self):
        self.assertEqual(paths.REPO_ROOT, ROOT)
        for name in ("AGENTS_DIR", "SKILLS_CATALOG", "BUNDLED_SKILLS_DIR", "SPACE_UI_DIR", "SCHEMA_DIR",
                     "PROJECT_TEMPLATE_DIR", "INSTALL_SCRIPT", "PROCESS_SCRIPT", "UPDATE_SCRIPT"):
            self.assertTrue(getattr(paths, name).exists(), name)

    def test_no_other_module_counts_folders_upwards(self):
        """Only its own folder may be found from ``__file__``; anything further up is asked here."""
        climbs = re.compile(r"__file__\)[^\n]*(\.parents\[|\.parent\.parent|\.parent\s*/\s*\"\.\.)"
                            r"|dirname\(\s*os\.path\.dirname")
        found = []
        for top in ("app", "routers", "services", "utils"):
            for path in sorted((ROOT / top).rglob("*.py")):
                relative = path.relative_to(ROOT).as_posix()
                if relative != "app/core/paths.py" and relative not in _OWN_BOOTSTRAP \
                        and climbs.search(path.read_text(encoding="utf-8")):
                    found.append(relative)
        self.assertEqual(found, [])

    def test_it_needs_nothing_else_of_the_program(self):
        """``utils/`` and scripts that run as a file import it, so it may not pull the services in."""
        code = ("import sys, app.core.paths\n"
                "print([m for m in sys.modules if m.split('.')[0] in ('services', 'utils', 'routers', 'config')])")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
