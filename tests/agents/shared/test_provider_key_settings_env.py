"""The provider-key routes for a `settings_env` recipe: the key goes into the agent's settings file and out again."""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.agents import config
from app.agents.shared.registry import manifests as agent_registry

URL = "/api/config/providers/openrouter/key"


class ProviderKeySettingsEnvTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Manifests are cached with their paths expanded, so they are read again under the temp home.
        for patch in (
            mock.patch.dict(os.environ, {"HOME": tmp.name, "AGENT_NAME": "claude_code"}),
            mock.patch.object(agent_registry, "_MANIFESTS", None),
            mock.patch.object(agent_registry, "_preferred", None),
        ):
            patch.start()
            self.addCleanup(patch.stop)

        self.agent = agent_registry.get_active_agent()
        self.settings = self.agent.config_file
        self.assertTrue(self.settings.is_relative_to(Path(tmp.name)), self.settings)
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.before = {"model": "opus", "env": {"MINE": "kept"}}
        self.settings.write_text(json.dumps(self.before))

        app = FastAPI()
        app.include_router(config.router)
        self.client = TestClient(app)

    def _saved(self) -> dict:
        return json.loads(self.settings.read_text())

    def test_save_adds_the_key_and_disconnect_takes_it_out(self):
        answer = self.client.post(URL, json={"api_key": " sk-test "})
        self.assertEqual((answer.status_code, answer.json()), (200, {"ok": True, "provider": "openrouter"}))
        self.assertEqual(self._saved(), {"model": "opus", "env": {
            "MINE": "kept",
            "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
            "ANTHROPIC_AUTH_TOKEN": "sk-test",
            "ANTHROPIC_API_KEY": "",
        }})

        answer = self.client.delete(URL)
        self.assertEqual((answer.status_code, answer.json()),
                         (200, {"ok": True, "provider": "openrouter", "disconnected": True}))
        self.assertEqual(self._saved(), self.before)

    def test_a_settings_file_that_is_no_object_is_left_alone(self):
        self.settings.write_text("[]")
        detail = f"{self.settings} does not contain a JSON object (found list)"
        answer = self.client.post(URL, json={"api_key": "sk-test"})
        self.assertEqual((answer.status_code, answer.json()), (500, {"detail": f"Failed to save key: {detail}"}))
        answer = self.client.delete(URL)
        self.assertEqual((answer.status_code, answer.json()), (500, {"detail": f"Failed to disconnect: {detail}"}))
        self.assertEqual(self.settings.read_text(), "[]")

    def test_disconnect_needs_a_settings_env_recipe(self):
        agent = dataclasses.replace(self.agent, providers={"openrouter": {"env_key": "OPENROUTER_API_KEY"}})
        with mock.patch.object(config, "get_active_agent", return_value=agent):
            answer = self.client.delete(URL)
        self.assertEqual((answer.status_code, answer.json()),
                         (400, {"detail": "Disconnect not supported for provider: openrouter"}))


if __name__ == "__main__":
    unittest.main()
