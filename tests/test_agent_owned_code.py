"""What moved out of the core into one agent's folder still answers as before (refactor step 5)."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers.cowork_agent import agents as agents_routes
from routers.cowork_agent import channels as channels_routes
from services.cowork_agent import providers_status_lib, skill_catalog
from services.cowork_agent.adapters.codex import providers_status as codex_status
from services.cowork_agent.adapters.openclaw import channels as openclaw_channels
from services.cowork_agent.adapters.openclaw import sessions as openclaw_sessions
from services.cowork_agent.engine.messages import convert_messages
from services.cowork_agent.registry import agent_registry as reg


def _said(role: str, text, n: int) -> dict:
    return {"type": "message", "id": f"m{n}", "timestamp": "2026-12-01T00:00:00Z",
            "message": {"role": role, "content": text}}


class RepeatedMessages(unittest.TestCase):
    LOG = [_said("user", "hi", 1), _said("user", [{"type": "text", "text": "hi"}], 2), _said("assistant", "hello", 3),
           _said("user", "hi", 4), _said("user", "bye", 5), {"type": "session"}]

    def test_openclaw_leaves_out_what_it_wrote_twice(self) -> None:
        kept = openclaw_sessions._without_repeats(self.LOG)
        self.assertEqual([m["id"] for m in convert_messages("s", kept)], ["m1", "m3", "m5"])

    def test_the_shared_form_keeps_every_message(self) -> None:
        self.assertEqual([m["id"] for m in convert_messages("s", self.LOG)], ["m1", "m2", "m3", "m4", "m5"])


class OauthTiles(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"CODEX_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_codex_is_connected_only_when_its_file_holds_a_login(self) -> None:
        for text, connected in ((None, False), ("", False), ("{broken", False), ("{}", False),
                                (json.dumps({"tokens": {"refresh_token": "r"}}), True)):
            with self.subTest(text=text):
                if text is not None:
                    (self.home / "auth.json").write_text(text, encoding="utf-8")
                self.assertIs(asyncio.run(codex_status.oauth_connected()), connected)

    def _status(self, **kwargs) -> dict:
        models = {"enabled": True, "oauth": {"codex": {"enabled": True}, "nobody": {"enabled": True}}}
        with mock.patch.object(providers_status_lib, "read_xo_models", return_value=models), \
             mock.patch.object(providers_status_lib, "own_oauth", return_value=models["oauth"]):
            return asyncio.run(providers_status_lib.build_providers_status(
                "hermes", anthropic_key_present=lambda: False, openai_key_present=lambda: False,
                openrouter_key_present=lambda: False, **kwargs))

    def test_a_tile_is_asked_of_the_agent_it_is_named_after(self) -> None:
        self.assertEqual(self._status()["oauth"], {"codex": {"connected": False}})     # no agent is called nobody

    def test_a_verdict_handed_over_is_not_asked_for_again(self) -> None:
        with mock.patch.object(codex_status, "oauth_connected", side_effect=AssertionError("asked again")):
            self.assertEqual(self._status(oauth_present={"codex": True})["oauth"], {"codex": {"connected": True}})


class ChannelSetUp(unittest.TestCase):
    def _add(self, recipe: dict) -> dict:
        agent = mock.Mock(channels={"slack": recipe})
        app = FastAPI()
        app.include_router(channels_routes.router)
        with mock.patch.object(channels_routes, "get_active_agent", return_value=agent), \
             mock.patch.object(channels_routes, "upsert_env_entry"), \
             mock.patch.object(channels_routes, "try_load_capability", return_value=openclaw_channels), \
             mock.patch.object(openclaw_channels, "_run_provisioning_bg", new=mock.AsyncMock()) as ran:
            answer = TestClient(app).post("/api/channels/add", json={"platform": "slack", "token": "t"})
        self.assertEqual(answer.status_code, 200)
        return {"body": answer.json(), "ran": ran.call_count}

    def test_a_recipe_with_commands_starts_them(self) -> None:
        got = self._add({"fields": {"token": "T"}, "config_batch": [{"path": "a", "value": 1}]})
        self.assertEqual(got, {"ran": 1, "body": {"ok": True, "platform": "slack", "restart_required": True,
                                                  "provisioning": "started"}})

    def test_a_recipe_without_commands_only_saves_the_tokens(self) -> None:
        got = self._add({"fields": {"token": "T"}})
        self.assertEqual((got["ran"], got["body"]["provisioning"], got["body"]["restart_required"]),
                         (0, "skipped", False))


class OwnedByAgents(unittest.TestCase):
    def test_the_patch_body_has_every_agents_own_fields(self) -> None:
        self.assertEqual(set(agents_routes.UpdateAgentBody.model_fields),
                         {"name", "description", "workspace", "model", "identity_name", "identity_emoji",
                          "system_prompt"})
        with self.assertRaises(ValueError):
            agents_routes.UpdateAgentBody(identity_emoji="x" * 33)

    def test_exactly_one_runtime_is_the_safe_boot(self) -> None:
        self.assertEqual([m.name for m in reg.runtimes() if m.raw.get("safe_boot")], ["opencode"])

    def test_the_catalogue_adds_the_agents_own_skills(self) -> None:
        self.assertEqual(set(skill_catalog.load_catalog()), {"okx", "okx-a2a-hermes", "okx-a2a-openclaw"})

    def test_health_names_the_commands_the_manifests_name(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CLI_PATH": "", "CODEX_CLI_PATH": "/opt/codex"}):
            self.assertEqual(reg.health_clis(local=False),
                             {"claude_cli": "/home/coder/.local/bin/claude", "codex_cli": "/opt/codex"})


if __name__ == "__main__":
    unittest.main()
