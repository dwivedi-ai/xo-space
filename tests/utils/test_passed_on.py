"""app.utils.passed_on: a name one module passes on is read, set and deleted on the module that owns it."""

import sys
import types
import unittest
from unittest import mock

from app.utils.passed_on import pass_on


class PassOnTests(unittest.TestCase):
    def setUp(self) -> None:
        self.owner = types.ModuleType("passed_on_owner")
        exec("LIMIT = 1\ndef limit():\n    return LIMIT\n", self.owner.__dict__)
        self.front = types.ModuleType("passed_on_front")
        patched = mock.patch.dict(sys.modules, {"passed_on_front": self.front})
        patched.start()
        self.addCleanup(patched.stop)
        pass_on("passed_on_front", {self.owner: ("LIMIT",)})

    def test_setting_a_name_sets_it_on_its_owner(self) -> None:
        self.front.LIMIT = 2
        self.assertEqual((self.owner.LIMIT, self.owner.limit(), self.front.LIMIT), (2, 2, 2))

    def test_reading_a_name_sees_what_its_owner_set(self) -> None:
        self.owner.LIMIT = 3
        self.assertEqual(self.front.LIMIT, 3)

    def test_a_patch_reaches_the_owner_and_is_undone(self) -> None:
        with mock.patch.object(self.front, "LIMIT", 9):
            self.assertEqual(self.owner.limit(), 9)
        self.assertEqual((self.owner.LIMIT, self.front.LIMIT), (1, 1))

    def test_other_names_stay_on_the_module(self) -> None:
        self.front.OTHER = 5
        self.assertFalse(hasattr(self.owner, "OTHER"))


if __name__ == "__main__":
    unittest.main()
