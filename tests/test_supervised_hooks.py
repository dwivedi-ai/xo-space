"""The server under the new install's supervisor: stop, restart, the commands
it shows and the settings file it writes. No process is ever signalled here."""

from __future__ import annotations

import asyncio
import os
import signal
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from starlette.requests import Request

from routers import space
from services import supervised
from services.cowork_agent import runtime_config
from services.cowork_agent.xo_projects_sync import config as sync_config
from services.doctor import inventory


class Hooks(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"QUIRQ_STATE_ROOT": str(self.root / "state"), "XO_SPACE_SUPERVISED": "1",
                                           "QUIRQ_MANAGED_CONTAINER": "true", "UVICORN_RELOAD": "0"})
        env.start()
        self.addCleanup(env.stop)
        kill = mock.patch("os.kill")
        self.kill = kill.start()
        self.addCleanup(kill.stop)
        sleep = mock.patch("asyncio.sleep", mock.AsyncMock())
        sleep.start()
        self.addCleanup(sleep.stop)
        self.request = Request({"type": "http", "client": ("127.0.0.1", 1), "headers": []})

    async def ended(self) -> None:
        others = asyncio.all_tasks() - {asyncio.current_task()}
        await asyncio.gather(*others)
        self.kill.assert_called_once_with(os.getpid(), signal.SIGTERM)


class StopTests(Hooks):
    async def test_a_stop_is_noted_before_the_process_ends(self) -> None:
        noted = []
        self.kill.side_effect = lambda *_: noted.append((self.root / "state/install/stop-requested").read_text())
        answer = await space.space_server_stop(self.request)
        self.assertEqual(answer, {"status": "stopping", "restart": "xo-space start"})
        await self.ended()
        self.assertEqual(noted, [str(os.getpid())])

    async def test_a_stop_that_cant_be_noted_is_refused(self) -> None:
        (self.root / "state").write_text("not a folder")
        with self.assertRaises(HTTPException) as refused:
            await space.space_server_stop(self.request)
        self.assertEqual(refused.exception.status_code, 503)
        self.kill.assert_not_called()

    async def test_without_the_supervisor_a_stop_is_as_before(self) -> None:
        os.environ.pop("XO_SPACE_SUPERVISED")
        answer = await space.space_server_stop(self.request)
        self.assertEqual(answer, {"status": "stopping", "restart": "./cowork-api.sh start"})
        await self.ended()
        self.assertFalse(supervised.stop_file().exists())


class RestartTests(Hooks):
    async def test_app_restart_ends_this_process_and_leaves_no_stop_note(self) -> None:
        import server  # noqa: PLC0415 - lazily: server's import runs its dotenv bootstrap
        with mock.patch.object(server, "spawn_detached") as spawn:
            answer = await server.app_restart()
        self.assertEqual(answer, {"status": "accepted", "message": "Restart triggered in background"})
        self.kill.assert_not_called()                     # answered first
        await self.ended()
        spawn.assert_not_called()
        self.assertFalse(supervised.stop_file().exists())

    def test_the_restart_mode_is_managed_and_the_command_is_the_new_one(self) -> None:
        self.assertEqual(runtime_config.restart_mode(), "managed")
        self.assertEqual(runtime_config._root_apply_command(), "xo-space restart")
        os.environ.pop("XO_SPACE_SUPERVISED")
        self.assertEqual(runtime_config._root_apply_command(), runtime_config.INSTALL_COMMAND)


class EnvFileTests(Hooks):
    def test_settings_go_to_the_named_file_and_nowhere_else(self) -> None:
        target = self.root / "settings" / "space.env"
        with mock.patch.dict(os.environ, {"XO_SPACE_ENV_FILE": str(target)}):
            self.assertEqual(sync_config.upsert_env({"BACKUP_PASSWORD": "one"}), target.resolve())
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            target.write_text("# mine\nBACKUP_PASSWORD=one\nOTHER=1\n")
            sync_config.upsert_env({"BACKUP_PASSWORD": "two"})
            self.assertEqual(target.read_text(), "# mine\nBACKUP_PASSWORD=two\nOTHER=1\n")
            with self.assertRaises(ValueError):
                sync_config.upsert_env({"BACKUP_PASSWORD": "x"}, env_path=self.root / "elsewhere.env")
            self.assertEqual(os.environ["BACKUP_PASSWORD"], "two")

    def test_without_it_the_checkouts_env_is_the_one(self) -> None:
        os.environ.pop("XO_SPACE_ENV_FILE", None)
        with mock.patch.object(sync_config, "_REPO_ROOT", self.root), \
                mock.patch.object(sync_config, "_DEFAULT_ENV_PATH", self.root / ".env"):
            self.assertEqual(sync_config.upsert_env({"BACKUP_PASSWORD": "one"}), (self.root / ".env").resolve())


class InventoryTests(unittest.TestCase):
    def test_the_doctor_knows_the_installs_folder(self) -> None:
        for rel in ("install/state.json", "install/backups/20261225-2.4.0/xo.db", "install/stop-requested"):
            self.assertFalse(inventory.spec_for(inventory.STATE, rel).parsed)
        self.assertIsNotNone(inventory.spec_for(inventory.STATE, "settings/space.env"))


if __name__ == "__main__":
    unittest.main()
