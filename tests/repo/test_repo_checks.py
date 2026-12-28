"""The repo-wide checks that the old .github/workflows/tests.yml ran by hand.

quirq infra's generated presubmit runs this suite with plain ``pytest``, and
``infra/repo.toml`` names each class below as its own target, so these checks
run in the quirq infra presubmit as well as in python-3.12.yml:

- route parity: ``scripts/check_route_parity.py`` (import gate + every agent
  runtime is the shared core plus exactly its own routes.py)
- plugin bundles: ``scripts/check_plugin_sync.sh`` plus a ``bash -n`` pass
  over the plugin entry scripts (what test-codex-plugin.yml ran)

The install.sh and uninstall.sh harnesses already run from
tests/test_install_sh.py and tests/test_uninstall_sh.py.

A missing bash fails these checks, and every subprocess runs with
the environment captured before any .env was loaded (see
tests/kits/required_tools.py), so no runner or data file can report them green.
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

from tests.kits.required_tools import clean_env, require_tools

ROOT = Path(__file__).resolve().parents[2]


class RepoCheckCase(unittest.TestCase):
    def run_check(self, argv: list[str], timeout: int = 300) -> None:
        proc = subprocess.run(argv, cwd=ROOT, env=clean_env(), capture_output=True, text=True,
                              timeout=timeout)
        if proc.returncode != 0:
            self.fail(f"{' '.join(argv)} exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}")


class RouteParity(RepoCheckCase):
    def test_route_parity(self) -> None:
        self.run_check([sys.executable, "scripts/check_route_parity.py"])


class PluginBundles(RepoCheckCase):
    def test_bundles_in_sync(self) -> None:
        bash = require_tools(self, "bash")["bash"]
        self.run_check([bash, "scripts/check_plugin_sync.sh"])

    def test_plugin_scripts_parse(self) -> None:
        bash = require_tools(self, "bash")["bash"]
        # One file per `bash -n`: given several, bash parses only the first and
        # passes the rest to it as arguments.
        for script in ("plugins/codex/scripts/space.sh", "plugins/claude_code/scripts/discover.sh"):
            with self.subTest(script=script):
                self.run_check([bash, "-n", script])


if __name__ == "__main__":
    unittest.main()
