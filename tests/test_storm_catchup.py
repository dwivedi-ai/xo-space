"""What a person catching up reads (v2): a thread's events with their times,
the chat's seen mark, and a thread's summary and git state on its view."""

from __future__ import annotations

import json

from tests.storm_comms_kit import CHOICE, CommsTestCase


class CatchUpTests(CommsTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()
        self.chat = await self.project()
        self.pc = await self.coordinator(self.chat)
        self.pc_token = await self.token(self.pc)
        root = await self.owner_message(self.chat, "Write docs")
        started = await self.call(self.pc_token, "create_task", message_id=root["id"], title="Docs",
                                  instructions="x", **CHOICE)
        self.ts = root["id"]
        self.thread_token = await self.token(started["session_id"])
        self.url = f"/api/chat/chats/{self.chat['id']}"

    async def test_bad_requests(self) -> None:
        none = await self.http.put("/api/chat/chats/chat_nope/seen")
        self.assertEqual((none.status_code, none.json()["detail"]["code"]), (404, "chat_not_found"))

    async def test_the_seen_mark_is_the_same_everywhere_and_never_moves_back(self) -> None:
        self.assertIsNone((await self.http.get(self.url)).json()["seen"])
        marked = (await self.http.put(f"{self.url}/seen")).json()["seen"]
        # The mark is the newest event when it was set: the one right before its own chat.seen (a background
        # event may land at any time, so the newest before the PUT isn't it).
        head = self.rows("SELECT max(seq) FROM events WHERE seq < (SELECT min(seq) FROM events "
                         "WHERE type = 'chat.seen')")[0][0]
        self.assertEqual(marked["seen_seq"], head)
        self.assertRegex(marked["seen_at"], r"Z$")
        self.assertEqual((await self.http.get(self.url)).json()["seen"], marked)
        listed = {c["id"]: c for c in (await self.http.get("/api/chat/chats")).json()["chats"]}
        self.assertEqual(listed[self.chat["id"]]["seen"], marked)
        older = (await self.http.put(f"{self.url}/seen", json={"seen_seq": 1})).json()["seen"]
        self.assertEqual(older, marked)                     # a slower device's older mark keeps the newer
        (event,) = [json.loads(d) for (d,) in self.rows("SELECT data FROM events WHERE type = 'chat.seen'")]
        self.assertEqual(event, {"id": self.chat["id"], **marked})
        await self.call(self.thread_token, "reply", text="More.")
        moved = (await self.http.put(f"{self.url}/seen", json={"seen_seq": 10**9})).json()["seen"]
        # As above: the newest event before the mark's own chat.seen, not the newest now.
        self.assertEqual(moved["seen_seq"], self.rows(
            "SELECT max(seq) FROM events WHERE type <> 'chat.seen' AND seq < (SELECT max(seq) FROM events "
            "WHERE type = 'chat.seen')")[0][0])

    async def test_a_thread_shows_its_summary_and_git_state(self) -> None:
        thread = (await self.http.get(f"{self.url}/threads/{self.ts}")).json()
        self.assertEqual((thread["summary"], thread["summary_at"], thread["git"]), (None, None, None))
        state = {"branch": "xo/thread-abc123", "merged": True}
        await self.kit.engine.write(lambda w: w.execute(
            "INSERT INTO thread_git (chat_id, thread_ts, state, checked_at) VALUES (?, ?, ?, ?)",
            (self.chat["id"], self.ts, json.dumps(state), w.now)))
        listed = (await self.http.get(f"{self.url}/threads")).json()["threads"]
        self.assertEqual([t["git"] for t in listed], [state])
