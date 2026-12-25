"""Which runtime answers while the wanted one isn't installed
(``app/agents/shared/lifecycle/stand_in.py``): the rule, the refresh that reads
the machine, a new thread's choice and what GET /api/chat/runtimes says."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from fastapi import FastAPI

from app.routers.chat import runtimes as runtimes_route
from app.services.limits import RuntimeFacts, Snapshot
from app.services.limits.model import frozen
from app.services.settings import service as runtime_config
from app.agents.shared.registry import manifests as reg
from app.services.engine import agent_choice as runtime_policy
from app.services.engine.agent_health import Health
from app.services.engine.agent_choice import NoRuntime, Policy, choose
from app.agents.shared.lifecycle import events, registry, stand_in
from app.agents.shared.lifecycle.contract import LifecycleSpec
from app.agents.shared.lifecycle.stand_in import Seen, decide

ORDER = ["a", "b", "c"]
IN, OUT, GONE = Seen(True, True), Seen(True, False), Seen(False)


class DecideTests(unittest.TestCase):
    def test_a_wanted_runtime_that_is_there_answers_and_says_nothing(self) -> None:
        got = decide(ORDER, "c", {"a": IN, "c": IN})
        self.assertEqual((got.agent, got.wanted, got.state, got.message), ("c", "c", "ready", None))
        self.assertEqual(decide(ORDER, "c", {"c": Seen(True, None)}).state, "ready")     # not known isn't signed out

    def test_a_missing_one_is_stood_in_for_by_the_first_ready_one_in_order(self) -> None:
        got = decide(ORDER, "c", {"a": OUT, "b": IN, "c": GONE})
        self.assertEqual((got.agent, got.wanted, got.state), ("b", "c", "standing_in"))
        self.assertEqual(got.message, "c isn't installed here, so b answers until it is.")
        self.assertEqual(decide(ORDER, "c", {"b": IN, "a": IN}).agent, "a")

    def test_one_that_is_only_signed_out_keeps_its_place(self) -> None:
        got = decide(ORDER, "c", {"a": IN, "c": OUT})
        self.assertEqual((got.agent, got.state), ("c", "signed_out"))
        self.assertIn("not signed in", got.message)

    def test_nothing_installed_changes_nothing_and_names_what_to_install(self) -> None:
        got = decide(ORDER, "c", {})
        self.assertEqual((got.agent, got.wanted, got.state), ("c", "c", "none_installed"))
        self.assertIn("Install c", got.message)

    def test_others_that_are_all_signed_out_dont_stand_in(self) -> None:
        got = decide(ORDER, "c", {"a": OUT, "b": Seen(True, None)})
        self.assertEqual((got.agent, got.state), ("c", "signed_out"))
        self.assertIn("(a, b)", got.message)

    def test_only_an_allowed_runtime_stands_in(self) -> None:
        self.assertEqual(decide(ORDER, "c", {"a": IN, "b": IN}, allowed=("b", "c")).agent, "b")
        got = decide(ORDER, "c", {"a": IN}, allowed=("b",))
        self.assertEqual((got.agent, got.wanted, got.state), ("c", "b", "none_installed"))    # b can be installed


def ok(agent: str, limit: str = "open") -> Health:
    return Health(agent, installed=True, logged_in=True, account="acct", limit=limit)


class ChooseTests(unittest.TestCase):
    """A new thread's runtime, ``fallback`` off."""

    def test_a_missing_default_goes_to_another_one_and_the_note_says_so(self) -> None:
        for policy, server in ((Policy(), "gone"), (Policy(default="gone"), "b")):
            for health in ([ok("b")], [Health("gone", installed=False), ok("b")]):
                with self.subTest(policy=policy, health=health):
                    got = choose(policy, health, wanted=None, server_default=server)
                    self.assertEqual((got.agent, got.fell_back_from), ("b", "gone"))
                    self.assertEqual(got.note, "gone isn't installed here, so this thread runs on b.")

    def test_the_first_in_boot_rank_order_takes_it(self) -> None:
        first, second = [m.name for m in reg.runtimes()][:2]
        got = choose(Policy(), [ok(second), ok(first)], wanted=None, server_default="gone")
        self.assertEqual(got.agent, first)
        self.assertEqual(choose(Policy(allowed=("gone", second)), [ok(first), ok(second)], wanted=None,
                                server_default="gone").agent, second)

    def test_one_at_its_limit_takes_it_only_when_no_other_can_and_says_it_waits(self) -> None:
        first, second = [m.name for m in reg.runtimes()][:2]
        self.assertEqual(choose(Policy(), [ok(first, "closed"), ok(second)], wanted=None,
                                server_default="gone").agent, second)
        got = choose(Policy(), [ok(first, "closed")], wanted=None, server_default="gone")
        self.assertEqual(got.agent, first)
        self.assertIn("waits", got.note)

    def test_an_explicit_pick_that_isnt_installed_stays_refused(self) -> None:
        with self.assertRaises(NoRuntime) as caught:
            choose(Policy(), [Health("gone", installed=False), ok("b")], wanted="gone", server_default="b")
        self.assertEqual(caught.exception.code, "no_runtime")

    def test_a_signed_out_default_isnt_switched(self) -> None:
        with self.assertRaises(NoRuntime) as caught:
            choose(Policy(), [Health("a", installed=True), ok("b")], wanted=None, server_default="a")
        self.assertEqual(caught.exception.code, "auth_required")


class Machine(unittest.IsolatedAsyncioTestCase):
    """The real manifests, each CLI a file in a temporary folder and each login a flag."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name)
        self.ranked = [m.name for m in reg.runtimes()]
        self.default = reg._safe_boot()
        self.other, self.third = [n for n in self.ranked if n != self.default][:2]
        self.signed_in: set[str] = set()
        self.slow = 0.0
        self.addCleanup(stand_in.reset)
        self.addCleanup(reg.set_preferred_runtime, None)
        stand_in.reset()

        def login(name: str) -> bool:
            time.sleep(self.slow)
            return name in self.signed_in

        def get(name: str):
            return SimpleNamespace(name=name, spec=LifecycleSpec(
                title=name.title(), binary=lambda: str(self.bin / name), logged_in=lambda: login(name)))
        self.manifest = mock.AsyncMock()
        for patch in (mock.patch.dict(os.environ), mock.patch.object(registry, "get", get),
                      mock.patch.object(registry, "cli_installed", lambda m: reg.installed(str(self.bin / m.name))),
                      mock.patch("app.agents.shared.xo_manifest.write_static_manifest", self.manifest),
                      mock.patch.object(runtime_policy, "write_static_manifest", self.manifest)):
            patch.start()
            self.addCleanup(patch.stop)
        for var in ("AGENT_NAME", "DEFAULT_AGENT"):
            os.environ.pop(var, None)

    def install(self, *names: str, signed_in: bool = True) -> None:
        for name in names:
            (self.bin / name).write_text("#!/bin/sh\n")
            (self.bin / name).chmod(0o755)
            (self.signed_in.add if signed_in else self.signed_in.discard)(name)

    def remove(self, name: str) -> None:
        (self.bin / name).unlink()


class RefreshTests(Machine):
    async def test_before_a_refresh_nothing_stands_in(self) -> None:
        self.install(self.other)
        self.assertEqual((reg.default_runtime(), reg.space_agent()), (self.default, self.default))

    async def test_nobody_chose_and_the_default_is_missing_until_it_is_installed(self) -> None:
        self.install(self.other)
        with self.assertLogs(stand_in.log, "WARNING") as logged:
            got = await stand_in.refresh()
            await stand_in.refresh()
        self.assertEqual(len(logged.output), 1)                        # once per change
        self.assertIn(got.message, logged.output[0])
        self.assertEqual((got.agent, got.wanted, got.state), (self.other, self.default, "standing_in"))
        self.assertEqual((reg.default_runtime(), reg.space_agent(), reg.wanted_runtime()),
                         (self.other, self.other, self.default))
        self.manifest.assert_awaited_once()                            # xo.json follows the Space's agent
        self.install(self.default)
        with self.assertLogs(stand_in.log, "INFO"):
            self.assertEqual((await stand_in.refresh()).state, "ready")
        self.assertEqual(reg.default_runtime(), self.default)

    async def test_a_chosen_one_that_is_gone_keeps_its_place_in_the_settings(self) -> None:
        reg.set_preferred_runtime(self.other)
        self.install(self.default, self.third)
        self.assertEqual((await stand_in.refresh()).agent, self.third)       # the first ready one in order
        self.assertEqual((reg.default_runtime(), reg.preferred_runtime()), (self.third, self.other))
        # Setup shows, and so saves, the chosen one; what stands in needs no restart.
        self.assertEqual(runtime_config.effective_settings()["agent_name"], self.other)
        self.install(self.other)
        await stand_in.refresh()
        self.assertEqual(reg.default_runtime(), self.other)

    async def test_agent_name_that_is_gone_is_stood_in_for_too(self) -> None:
        for var in ("AGENT_NAME", "DEFAULT_AGENT"):
            with self.subTest(var=var), mock.patch.dict(os.environ, {var: self.other}):
                self.install(self.third)
                got = await stand_in.refresh()
                self.assertEqual((got.agent, got.wanted, reg.space_agent()), (self.third, self.other, self.third))

    async def test_a_new_choice_isnt_answered_by_the_old_ones_stand_in(self) -> None:
        self.install(self.other)
        await stand_in.refresh()
        reg.set_preferred_runtime(self.third)
        self.assertEqual(reg.default_runtime(), self.third)

    async def test_signed_out_doesnt_switch(self) -> None:
        self.install(self.default, signed_in=False)
        self.install(self.other)
        self.assertEqual((await stand_in.refresh()).state, "signed_out")
        self.assertEqual(reg.default_runtime(), self.default)

    async def test_none_installed_changes_nothing(self) -> None:
        got = await stand_in.refresh()
        self.assertEqual((got.agent, got.state), (self.default, "none_installed"))
        self.assertEqual(reg.default_runtime(), self.default)

    async def test_an_exception_agent_keeps_the_spaces_chat(self) -> None:
        exception = next(m.name for m in reg.all_agents() if m.boot_rank is None and m.binary)
        self.install(self.other)
        with mock.patch.dict(os.environ, {"AGENT_NAME": exception}):
            await stand_in.refresh()
            self.assertEqual((reg.space_agent(), reg.default_runtime()), (exception, self.other))
            self.assertEqual(reg.chosen(reg.space_agent()), exception)

    async def test_a_login_check_that_hangs_holds_nothing_up(self) -> None:
        self.install(self.default)
        self.slow = 0.3
        with mock.patch.object(stand_in, "LOGIN_WAIT_S", 0.02):
            self.assertEqual((await stand_in.refresh()).state, "ready")
        self.signed_in.clear()
        self.assertEqual((await stand_in.refresh()).state, "signed_out")     # joins the check, then its answer counts

    async def test_a_change_through_xo_and_one_the_advisory_sees_refresh_it(self) -> None:
        advisory, heard = SimpleNamespace(on_change=lambda fn: heard.append(fn) or (lambda: heard.remove(fn))), []
        with mock.patch.object(events, "_on_change", []), mock.patch.object(stand_in, "_listening", False):
            stand_in.watch(advisory)
            stand_in.watch(advisory)                                   # a second boot listens once
            self.assertEqual((len(heard), len(events._on_change)), (1, 1))
            self.install(self.other)
            await events.changed(self.other)
            self.assertEqual(reg.default_runtime(), self.other)
            self.remove(self.other)
            self.install(self.third)
            snapshot = Snapshot(1, "", runtimes=frozen({self.third: RuntimeFacts(self.third, True, True)}))
            heard[0](snapshot, ())
            await asyncio.gather(*stand_in._tasks)
            self.assertEqual(reg.default_runtime(), self.third)
            heard[0](snapshot, ())                                     # usage alone changed: nothing is read
            self.assertEqual(stand_in._tasks, set())

    async def test_the_policy_is_loaded_with_its_allowed_list_and_never_written(self) -> None:
        self.install(self.other, self.third)
        stored = {"default": self.default, "allowed": [self.default, self.third]}
        engine = SimpleNamespace(advisory=SimpleNamespace(on_change=lambda fn: lambda: None),
                                 store=SimpleNamespace(read=mock.AsyncMock(return_value=stored)))
        with mock.patch.object(events, "_on_change", []), mock.patch.object(stand_in, "_listening", False):
            await runtime_policy.load(engine)
        self.assertEqual((reg.default_runtime(), reg.preferred_runtime()), (self.third, self.default))
        await runtime_policy._mirror({"allowed": [self.default, self.other]})      # the policy changed
        self.assertEqual(reg.default_runtime(), self.other)


class RouteTests(Machine):
    async def test_the_list_says_who_answers_and_corrects_itself(self) -> None:
        async def described(name, _runtime, default):
            return {"name": name, "default": name == default}
        app = FastAPI()
        app.include_router(runtimes_route.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            with mock.patch.object(runtimes_route, "_describe", described):
                body = (await client.get("/api/chat/runtimes")).json()
                self.assertEqual((body["runtimes"][0]["name"], body["choice"]["state"]), (self.default, "none_installed"))
                self.install(self.other)                               # outside XO
                body = (await client.get("/api/chat/runtimes")).json()
        self.assertEqual(body["choice"], {
            "agent": self.other, "wanted": self.default, "state": "standing_in",
            "message": f"{self.default.title()} isn't installed here, so {self.other.title()} answers until it is."})
        self.assertEqual([r["name"] for r in body["runtimes"] if r["default"]], [body["runtimes"][0]["name"]])
        self.assertEqual(body["runtimes"][0]["name"], self.other)


if __name__ == "__main__":
    unittest.main()
