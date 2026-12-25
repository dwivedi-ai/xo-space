"""The one row builder: a runtime's models route (aliases inside a model's
row) and comms' list_models."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.engine import catalog_rows
from services.cowork_agent.storm.engine.catalog import Catalog

MODELS = [c.ModelInfo(id="big", name="Big", is_default=True, default_effort="high", aliases={"big-x": "high"},
                      effort_options=(c.EffortOption(id="low", label="Low"), c.EffortOption(id="high", label="High",
                                                                                            description="deep"))),
          c.ModelInfo(id="local/q", takes_effort=False, source="Ollama")]


class RowsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = Catalog.of("rt", MODELS)

    def test_runtime_rows_keep_aliases_inside_their_models_row(self) -> None:
        rows = catalog_rows.runtime_rows(self.catalog)
        self.assertEqual([r["id"] for r in rows], ["big", "local/q"])
        self.assertEqual((rows[0]["aliases"], rows[0]["offered"], rows[0]["efforts"]), ({"big-x": "high"}, True,
                                                                                       ("low", "high")))
        self.assertNotIn("alias_of", rows[0])

    def test_agent_rows_are_the_offered_models_with_their_efforts(self) -> None:
        self.assertEqual(catalog_rows.agent_rows(self.catalog), [
            {"id": "big", "name": "Big", "description": None, "is_default": True, "default_effort": "high",
             "efforts": [{"id": "low", "label": "Low", "description": None},
                         {"id": "high", "label": "High", "description": "deep"}]},
            {"id": "local/q", "name": None, "description": None, "is_default": False, "default_effort": None,
             "efforts": []}])

    def test_last_used(self) -> None:
        def runtime(behaviour):
            return SimpleNamespace(features=lambda: SimpleNamespace(features={"models": SimpleNamespace(
                behaviour=behaviour)}))
        self.assertTrue(catalog_rows.last_used(runtime(catalog_rows.LAST_USED)))
        self.assertFalse(catalog_rows.last_used(runtime(None)))
        self.assertFalse(catalog_rows.last_used(None))


def test_saved_models_round_trip_every_field():
    import dataclasses
    from services.cowork_agent.adapters.kept_check import saved_models
    raw = [dataclasses.asdict(m) for m in MODELS]
    assert saved_models(raw) == MODELS
