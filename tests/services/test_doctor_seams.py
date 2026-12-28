"""The private names the doctor borrows from other modules still exist.

Copying a safety rule is worse than importing a private name, so the doctor
imports them. A rename must fail here, loudly and in one place, rather than
at server start (app/routers/mount.py imports the doctor router).
"""

from __future__ import annotations

import importlib
import unittest


class PrivateSeamsTests(unittest.TestCase):
    SEAMS = (
        ("app.core.paths.project_layout", "_is_safe_runtime_key"),
        ("app.services.activity.migrate", "_pending_sources"),
        ("app.services.settings.service", "_as_bool"),
        ("app.services.connections.service", "_live_last_error"),
    )

    def test_every_borrowed_private_name_exists_and_is_callable(self) -> None:
        for module_name, attribute in self.SEAMS:
            with self.subTest(seam=f"{module_name}.{attribute}"):
                module = importlib.import_module(module_name)
                self.assertTrue(callable(getattr(module, attribute, None)))

    def test_borrowed_private_state_exists(self) -> None:
        module = importlib.import_module("app.services.issues.sync")
        self.assertIsInstance(getattr(module, "_cooldowns", None), dict)


if __name__ == "__main__":
    unittest.main()
