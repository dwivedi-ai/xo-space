"""Conversations OpenClaw and Hermes held before their chat left Space still
list, search and open through the routes, from each agent's own store; and a
Space set to an agent this version doesn't have starts on the default agent.
"""

from __future__ import annotations

import json
import sqlite3
import unittest

from tests.kits.frozen_sandbox import Sandbox

OPENCLAW_CHAT = "0c000000-0000-4000-8000-000000000001"
HERMES_CHAT, HERMES_PROFILE_CHAT = "hermes-default-1", "hermes-work-1"
CHATS = (OPENCLAW_CHAT, HERMES_CHAT, HERMES_PROFILE_CHAT)
#: The columns ``hermes/state_db.py`` reads, from Hermes's own schema.
HERMES_SCHEMA = """
CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, model TEXT, started_at REAL, ended_at REAL,
                       message_count INTEGER);
CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, tool_call_id TEXT,
                       tool_calls TEXT, tool_name TEXT, timestamp REAL, finish_reason TEXT, reasoning TEXT);
"""

READ = """
import contextlib, io, json
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    import server
    from fastapi.testclient import TestClient
    client = TestClient(server.app)
    get = lambda path: client.get(path).json()
    out = {"listed": {s["id"]: [s["title"], s["agent"]] for s in get("/api/sessions")},
           "found": [s["session"]["id"] for s in get("/api/sessions/search?q=budget")],
           "opened": {i: get(f"/api/messages/{i}") for i in %r},
           "transcripts": {i: get(f"/api/sessions/{i}/transcript") for i in %r}}
print(json.dumps(out))
""" % (CHATS, CHATS)

START = """
import contextlib, io, json
log = io.StringIO()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(log):
    import server
    from fastapi.testclient import TestClient
    from app.services.settings import service as runtime_config
    from app.agents.shared.registry.manifests import get_active_agent, wanted_runtime
    with TestClient(server.app) as client:
        out = {"health": client.get("/health").status_code, "agent": get_active_agent().name, "wanted": wanted_runtime(),
               "saved": runtime_config.saved_settings(), "setup": client.get("/api/runtime-config").status_code}
print(json.dumps({**out, "log": log.getvalue()}))
"""


def seed_openclaw(home) -> None:
    folder = home / ".openclaw" / "agents" / "main" / "sessions"
    folder.mkdir(parents=True)
    (folder / "sessions.json").write_text(json.dumps(
        {"openclaw:main:web:1": {"sessionId": OPENCLAW_CHAT, "updatedAt": 1760000000000}}), encoding="utf-8")
    records = [{"type": "message", "id": f"m{n}", "timestamp": f"2025-10-09T08:00:0{n}Z",
                "message": {"role": role, "content": [{"type": "text", "text": text}]}}
               for n, (role, text) in enumerate((("user", "Plan the budget"), ("assistant", "OpenClaw's plan")))]
    (folder / f"{OPENCLAW_CHAT}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def seed_hermes(folder, chat: str, reply: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(folder / "state.db") as conn:
        conn.executescript(HERMES_SCHEMA)
        conn.execute("INSERT INTO sessions VALUES (?, 'Budget review', 'some-model', 1760000000, 1760000060, 2)", (chat,))
        conn.executemany("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                         [(chat, "user", "Review the budget", 1760000000), (chat, "assistant", reply, 1760000060)])
    conn.close()


class OldChatsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        box = Sandbox()
        try:
            seed_openclaw(box.home)
            seed_hermes(box.home / ".hermes", HERMES_CHAT, "Hermes's review")
            seed_hermes(box.home / ".hermes" / "profiles" / "work", HERMES_PROFILE_CHAT, "The work profile's review")
            cls.seen = box.probe(READ, only=["openclaw", "hermes", "opencode"])
        finally:
            box.cleanup()

    def test_each_agents_space_lists_and_finds_its_own(self) -> None:
        self.assertEqual(self.seen["openclaw"]["listed"], {OPENCLAW_CHAT: ["Plan the budget", "main"]})
        self.assertEqual(self.seen["openclaw"]["found"], [OPENCLAW_CHAT])
        self.assertEqual(self.seen["hermes"]["listed"], {HERMES_CHAT: ["Budget review", "default"],
                                                         HERMES_PROFILE_CHAT: ["Budget review", "work"]})
        self.assertEqual(set(self.seen["hermes"]["found"]), {HERMES_CHAT, HERMES_PROFILE_CHAT})

    def test_every_chat_opens_by_id_on_any_space(self) -> None:
        replies = dict(zip(CHATS, ("OpenClaw's plan", "Hermes's review", "The work profile's review")))
        for space, seen in self.seen.items():
            for chat, reply in replies.items():
                with self.subTest(space=space, chat=chat):
                    self.assertEqual(seen["opened"][chat]["total"], 2)
                    self.assertIn(reply, json.dumps(seen["opened"][chat]["messages"]))
                    if chat in seen["listed"]:  # the transcript view covers the Space's own agent only
                        bubbles = seen["transcripts"][chat]["messages"]
                        self.assertEqual([m["role"] for m in bubbles], ["user", "assistant"])
                        self.assertIn(reply, bubbles[1]["content"])


class UnknownAgentTests(unittest.TestCase):
    def test_a_space_set_to_an_agent_that_is_gone_starts_on_the_default_and_says_so(self) -> None:
        """The default is what the Space wants and shows as its setting. The runtime that is here answers until the
        default is installed; with none here, the default itself does."""
        box = Sandbox()
        try:
            settings = box.root / "state" / "settings"
            settings.mkdir()
            (settings / "runtime.env").write_text("AGENT_NAME=no-such-agent\n", encoding="utf-8")
            with_one = box.probe(START, only=["no-such-agent"])["no-such-agent"]
            with_none = box.probe(START, only=["no-such-agent"], env={"PATH": "/usr/bin:/bin"})["no-such-agent"]
        finally:
            box.cleanup()
        for seen, answers in ((with_one, "claude_code"), (with_none, "opencode")):
            with self.subTest(answers=answers):
                self.assertEqual((seen["health"], seen["setup"], seen["wanted"], seen["agent"]),
                                 (200, 200, "opencode", answers))
                self.assertEqual(seen["saved"]["agent_name"], "opencode")
                self.assertEqual(seen["log"].count("AGENT_NAME='no-such-agent' names no agent this version has"), 1)


if __name__ == "__main__":
    unittest.main()
