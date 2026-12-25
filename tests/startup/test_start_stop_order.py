"""What the server starts and stops, and in which order, is what it was before ``server.py`` was split.

``fixtures/golden/start-stop-order.json`` was recorded from the ``server.py``
of 7eb119e3 (see ``start_stop_probe.py``). A step added on purpose is added
there too, in the place it runs.
"""

import json
import unittest
from pathlib import Path

from tests.kits.frozen_sandbox import Sandbox
from tests.startup.start_stop_probe import ORDER_ENV, ORDER_PROBE

GOLDEN = Path(__file__).parents[1] / "fixtures" / "golden" / "start-stop-order.json"
AGENT = "claude_code"


class StartStopOrderTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        box = Sandbox()
        cls.addClassCleanup(box.cleanup)
        cls.now = box.probe(ORDER_PROBE, only=[AGENT], env=ORDER_ENV)[AGENT]
        cls.golden = json.loads(GOLDEN.read_text(encoding="utf-8"))

    def test_it_starts_in_the_same_order(self):
        self.assertEqual(self.now["start"], self.golden["start"])

    def test_it_stops_in_the_same_order(self):
        self.assertEqual(self.now["stop"], self.golden["stop"])

    def test_the_doctor_is_told_about_the_same_background_tasks(self):
        self.assertEqual(self.now["registered"], self.golden["registered"])

    def test_the_parts_of_the_engine_hear_of_each_other(self):
        self.assertEqual(self.now["handlers"], self.golden["handlers"])


if __name__ == "__main__":
    unittest.main()
