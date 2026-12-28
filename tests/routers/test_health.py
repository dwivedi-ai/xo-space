"""``/health``.

``/health``'s only known consumer checks ``res.ok``; its keys are pinned here so
a change to them is deliberate.
"""

from __future__ import annotations

import asyncio
import unittest

# Imported at module scope, as in test_xo_root_identity: importing it loads
# the environment once, before any test sets up its own environment.
from app.core.version import VERSION  # noqa: E402
from app.routers.health import health_check  # noqa: E402


class HealthRouteTests(unittest.TestCase):
    def test_health_reports_exactly_these_keys(self) -> None:
        body = asyncio.run(health_check())
        self.assertEqual(body["status"], "healthy")
        self.assertEqual(body["version"], VERSION)
        self.assertEqual(
            set(body),
            {"status", "version", "timestamp", "chat_api_url", "stage", "auth", "claude_cli", "codex_cli"},
        )


if __name__ == "__main__":
    unittest.main()
