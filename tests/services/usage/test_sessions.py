from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from app.services.activity import session_overview as session_telemetry


class CombinedSessionsTests(unittest.TestCase):
    @staticmethod
    def _runtime(name: str):
        return SimpleNamespace(name=name, label=name.title(), cost="estimated", config={})

    @staticmethod
    def _good_payload() -> dict:
        return {
            "source": {
                "id": "good",
                "label": "Good",
                "cost_status": "estimated",
            },
            "meta_priority": 1,
            "meta": {"pricing_version": "v1"},
            "totals": {"sessions": 1, "tokens": 10, "cost_usd": 1.5},
            "project_keys": ["/work/a"],
            "sessions": [
                {
                    "id": "one",
                    "key": "good:one",
                    "agent": "good",
                    "started_at": "2026-01-01T00:00:00Z",
                }
            ],
            "daily_models": [],
            "daily_sessions": [],
            "daily_tools": [],
        }

    def test_one_bad_provider_does_not_hide_healthy_data(self) -> None:
        rows = [(self._runtime("bad"), None, "not ready"),
                (self._runtime("good"), self._good_payload(), None)]
        with mock.patch.object(session_telemetry.telemetry, "sessions", return_value=rows):
            data = session_telemetry.build_session_telemetry()

        self.assertEqual(data["totals"]["sessions"], 1)
        self.assertEqual(data["sessions"][0]["key"], "good:one")
        statuses = {
            row["id"]: row["status"] for row in data["meta"]["sources"]
        }
        self.assertEqual(statuses, {"bad": "unavailable", "good": "available"})

    def test_unavailable_provider_is_logged_once_until_it_changes(self) -> None:
        # The watcher rebuilds this view every tick; a runtime that is simply
        # not installed must not repeat the same warning on every rebuild.
        good = (self._runtime("good"), self._good_payload(), None)
        flaky = self._runtime("flaky")
        answers = [[(flaky, None, "state DB not found"), good], [(flaky, None, "state DB not found"), good],
                   [(flaky, None, "permission denied"), good], [(flaky, self._good_payload(), None), good]]
        session_telemetry._unavailable_reasons.clear()
        self.addCleanup(session_telemetry._unavailable_reasons.clear)
        with mock.patch.object(session_telemetry.telemetry, "sessions", side_effect=answers), \
                mock.patch("builtins.print") as fake_print:
            for _ in range(4):
                session_telemetry.build_session_telemetry()

        lines = [str(call.args[0]) for call in fake_print.call_args_list]
        self.assertEqual(
            [line.split(" — ")[0] for line in lines],
            [
                "⚠️ session telemetry provider flaky unavailable (state DB not found)",
                "⚠️ session telemetry provider flaky unavailable (permission denied)",
                "✅ session telemetry provider flaky available again",
            ],
        )


if __name__ == "__main__":
    unittest.main()
