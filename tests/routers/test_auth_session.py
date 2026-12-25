"""The browser sign-in to XO outlives a restart (app/core/identity/sign_in.py)."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app.core.identity import sign_in as auth

TOKEN = "xo-made-up-token-1234567890"
LOG = "app.core.identity.sign_in"


class SavedSignInTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patched in (patch.dict(os.environ, {"QUIRQ_STATE_ROOT": tmp.name}), patch.object(auth, "XO_API_KEY", None),
                        patch.object(auth, "auth_state", dict.fromkeys(auth.auth_state)),
                        patch.object(auth, "_read_from", None)):
            patched.start()
            self.addCleanup(patched.stop)
        self.file = Path(tmp.name) / "secrets" / "xo-session.json"

    def restart(self) -> None:
        auth.auth_state.update(dict.fromkeys(auth.auth_state))
        auth._read_from = None

    def sign_in(self, **options) -> None:
        auth.set_auth_token(TOKEN, refresh_token="made-up-refresh", user_id="user_1", auth_session_id="s1",
                            **{"expires_in": 3600, **options})

    def test_a_sign_in_is_there_after_a_restart(self) -> None:
        self.sign_in()
        before = auth.get_auth_state()
        self.restart()
        self.assertEqual(auth.get_auth_token(), TOKEN)
        self.assertEqual(auth.get_auth_state(), before)
        self.assertEqual(before["token_source"], "session")

    def test_the_file_is_the_owners_alone_and_holds_no_refresh_token(self) -> None:
        self.sign_in()
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)
        self.assertEqual(set(json.loads(self.file.read_text())),
                         {"access_token", "expires_at", "user_id", "auth_session_id"})

    def test_signing_out_removes_it_for_good(self) -> None:
        self.sign_in()
        auth.clear_auth_token()
        self.assertFalse(self.file.exists())
        self.restart()
        self.assertIsNone(auth.get_auth_token())

    def test_an_expired_sign_in_is_dropped(self) -> None:
        self.sign_in()
        saved = json.loads(self.file.read_text())
        saved["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.file.write_text(json.dumps(saved))
        self.restart()
        self.assertIsNone(auth.get_auth_token())
        self.assertFalse(self.file.exists())

    def test_a_sign_in_without_an_end_is_kept(self) -> None:
        self.sign_in(expires_in=None)
        self.restart()
        self.assertEqual(auth.get_auth_token(), TOKEN)

    def test_a_broken_file_means_signed_out_and_never_shows_its_content(self) -> None:
        for content in (f'{{"access_token": "{TOKEN}"', "[]", '{"access_token": 5}',
                        f'{{"access_token": "{TOKEN}", "expires_at": "soon"}}'):
            with self.subTest(content=content):
                self.file.parent.mkdir(exist_ok=True)
                self.file.write_text(content)
                self.restart()
                with self.assertLogs(LOG, "WARNING") as logs:
                    self.assertIsNone(auth.get_auth_token())
                self.assertNotIn(TOKEN, "".join(logs.output))

    def test_a_folder_that_cant_be_written_keeps_the_sign_in_until_the_restart(self) -> None:
        with patch.object(auth, "write_text_durable", side_effect=OSError("read-only")), \
                self.assertLogs(LOG, "WARNING") as logs:
            self.sign_in()
        self.assertEqual(auth.get_auth_token(), TOKEN)
        self.assertNotIn(TOKEN, "".join(logs.output))

    def test_an_api_key_still_wins(self) -> None:
        self.sign_in()
        with patch.object(auth, "XO_API_KEY", "ak_made_up"):
            self.assertEqual(auth.get_auth_token(), "ak_made_up")
            self.assertEqual(auth.get_auth_state()["token_source"], "api_key")


if __name__ == "__main__":
    unittest.main()
