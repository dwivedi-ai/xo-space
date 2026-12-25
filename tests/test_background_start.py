"""A background task starts when its feature is set up, also while Space runs (``app/workers/``)."""

import asyncio
import dataclasses
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from app.workers import registry
from app.workers.registry import WORKERS, Workers
from app.workers.worker import Worker
from services import background


class WaitingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        background.reset_for_tests()
        self.addCleanup(background.reset_for_tests)
        self.ran = []
        self.set_up = False

    def worker(self, **changes) -> Worker:
        async def run():
            self.ran.append("ran")
            await asyncio.Event().wait()
        return dataclasses.replace(Worker(name="usage", run=run, failed="x", ready=lambda: self.set_up,
                                          look_every_s=0.001), **changes)

    async def until(self, holds):
        async with asyncio.timeout(5):
            while not holds():
                await asyncio.sleep(0.001)

    async def test_it_starts_once_its_feature_is_set_up(self):
        workers = Workers()
        with mock.patch.dict(WORKERS, {"usage": self.worker()}):
            workers.start("usage")
            await asyncio.sleep(0.02)
            self.assertEqual(self.ran, [])
            self.assertNotIn("usage", background.snapshot(), "the Doctor does not judge a job that waits")
            self.set_up = True
            await self.until(lambda: self.ran)
            self.assertEqual(background.snapshot()["usage"]["state"], "running")
            await workers.stop()
        self.assertEqual(self.ran, ["ran"])
        self.assertEqual(background.snapshot()["usage"]["state"], "cancelled")

    async def test_one_that_is_set_up_starts_at_once(self):
        self.set_up = True
        workers = Workers()
        with mock.patch.dict(WORKERS, {"usage": self.worker()}):
            workers.start("usage")
            self.assertIn("usage", background.snapshot())
            await workers.stop()

    async def test_one_that_still_waits_stops_with_the_server(self):
        workers = Workers()
        with mock.patch.dict(WORKERS, {"usage": self.worker(look_every_s=60)}):
            workers.start("usage")
            await asyncio.wait_for(workers.stop(), 5)
        self.assertEqual(self.ran, [])

    async def test_a_look_that_fails_is_tried_again(self):
        looks = iter([OSError("busy"), OSError("busy"), False, True])

        def ready():
            look = next(looks)
            if isinstance(look, Exception):
                raise look
            return look
        workers = Workers()
        with mock.patch.dict(WORKERS, {"usage": self.worker(ready=ready)}):
            workers.start("usage")
            await self.until(lambda: self.ran)
            await workers.stop()

    async def test_one_that_ends_badly_does_not_keep_the_rest_running(self):
        async def bad():
            try:
                await asyncio.Event().wait()
            finally:
                raise RuntimeError("badly")
        workers = Workers()
        self.set_up = True
        with mock.patch.dict(WORKERS, {"usage": self.worker(run=bad), "watcher": self.worker(name="watcher")}):
            workers.start("usage")
            workers.start("watcher")
            await asyncio.sleep(0.01)
            watcher = workers._tasks["watcher"]
            await workers.stop()
        self.assertTrue(watcher.cancelled())


class SignInTest(unittest.IsolatedAsyncioTestCase):
    """A start link's sign-in may not hold the start up when there is no network."""

    def setUp(self):
        from app.workers import sign_in
        self.sign_in = sign_in
        for patch in (mock.patch.object(sign_in, "XO_API_KEY", ""),
                      mock.patch.object(sign_in, "RETRY_DELAYS_S", (0.001,)),
                      mock.patch.object(sign_in, "START_WAITS_S", 0.05),
                      mock.patch.dict(os.environ, {"XO_AUTH_SESSION_ID": "session", "XO_POLL_TOKEN": "token"})):
            patch.start()
            self.addCleanup(patch.stop)

    async def start(self, consume):
        with mock.patch.object(self.sign_in, "consume_auth_flow", consume):
            task = await asyncio.wait_for(self.sign_in.sign_in_from_start_link(), 5)
            if task is not None:
                task.cancel()
                await asyncio.wait({task})
            return task

    async def test_an_answer_ends_it(self):
        refused = mock.AsyncMock(side_effect=HTTPException(status_code=410, detail="used"))
        self.assertIsNone(await self.start(refused))
        self.assertEqual(refused.await_count, 1)

    async def test_without_a_network_it_tries_until_xo_answers(self):
        away = self.sign_in.XOUnreachable(status_code=500, detail="offline")
        consume = mock.AsyncMock(side_effect=[away, away, {}])
        self.assertIsNone(await self.start(consume))
        self.assertEqual(consume.await_count, 3)

    async def test_the_start_goes_on_while_xo_is_silent(self):
        async def silent(**_):
            await asyncio.Event().wait()
        self.assertIsNotNone(await self.start(silent))


class ReadyTest(unittest.TestCase):
    """What "set up" means for each feature: false in an empty Space, true once it is there."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        env = mock.patch.dict(os.environ, {"QUIRQ_STATE_ROOT": str(self.root / "state"),
                                           "XO_PROJECTS_ROOT": str(self.root / "projects")})
        env.start()
        self.addCleanup(env.stop)

    def ready(self, name: str) -> bool:
        return registry.is_ready(WORKERS[name])

    def test_connections(self):
        self.assertFalse(self.ready("connections poller"))
        folder = self.root / "state" / "connections" / "gmail"
        folder.mkdir(parents=True)
        (folder / "config.json").write_text("{}")
        self.assertTrue(self.ready("connections poller"))

    def test_github_issues(self):
        self.assertFalse(self.ready("github poller"))
        xo = self.root / "projects" / "one" / ".xo"
        xo.mkdir(parents=True)
        (xo / "project.json").write_text('{"git": {"remote_url": "https://example.com/a/b.git"}}')
        self.assertFalse(self.ready("github poller"))
        (xo / "project.json").write_text('{"git": {"remote_url": "https://github.com/a/b.git"}}')
        self.assertTrue(self.ready("github poller"))

    def test_usage_reporting(self):
        for token in (None, "token"):
            with mock.patch("routers.auth.auth.get_auth_token", return_value=token):
                self.assertEqual(self.ready("usage sync"), token is not None)

    def test_the_connector_gateway(self):
        composio = "services.cowork_agent.connectors.composio."
        for key, agents in ((False, ["a"]), (True, []), (True, ["a"])):
            with mock.patch(composio + "byo_key.configured", return_value=key), \
                    mock.patch(composio + "service.gateway_install_agents", return_value=agents):
                self.assertEqual(self.ready("gateway reconcile"), key and bool(agents))


if __name__ == "__main__":
    unittest.main()
