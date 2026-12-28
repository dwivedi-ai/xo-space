"""What a web page may ask (``app/middleware/page_guard.py``), sent the way each
caller really sends it: xo-swarm's server, a program on this machine, Space's
own page, and another website.

Which *names* Space answers under is ``browser_guard``'s Host rule, tested with it.
"""

from __future__ import annotations

import logging
import os
import unittest
from unittest import mock

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

from app.middleware import page_guard
from app.middleware.browser_guard import add_browser_write_guard, add_forwarding_middleware
from app.routers.shared import ui_writer

HERE = "http://localhost:5002"
HOSTED = "xo-space--ws--me.coder.example.com"
CODER = "https://{{port}}--ws--me.coder.example.com"         # VSCODE_PROXY_URI of the workspace HOSTED is in
FRONTEND = "http://localhost:3000"
KEY = "k" * 64

# Node adds sec-fetch-mode to every request by itself.
SWARM = {"host": HOSTED, "authorization": "Bearer x", "coder-session-token": "t", "sec-fetch-mode": "cors"}
PROGRAM: dict[str, str] = {}
OWN_PAGE = {"origin": HERE, "sec-fetch-site": "same-origin"}
OWN_PAGE_GET = {"sec-fetch-site": "same-origin"}        # a browser names no origin on a plain GET
HOSTED_PAGE = {"host": HOSTED, "origin": f"https://{HOSTED}", "sec-fetch-site": "same-origin"}
OTHER_SITE = {"origin": "https://other.example", "sec-fetch-site": "cross-site"}
OTHER_SITE_GET = {"sec-fetch-site": "cross-site", "referer": "https://other.example/"}

EIGHT = [("POST", "/api/files/list-directory"), ("POST", "/api/files/content"), ("POST", "/api/files/upload"),
         ("GET", "/api/secrets/env"), ("PUT", "/api/secrets/env"), ("GET", "/api/secrets/A_KEY/reveal"),
         ("PUT", "/api/secrets"), ("GET", "/api/agents/hermes/work/secrets"), ("PUT", "/api/agents/hermes/work/secrets")]

#: The ones that answer with key values.
KEY_READS = [path for method, path in EIGHT if method == "GET"]


def guarded(app: FastAPI) -> TestClient:
    page_guard.add_page_guard(app)
    add_browser_write_guard(app, [FRONTEND])
    add_forwarding_middleware(app)
    return TestClient(app, base_url=HERE, client=("127.0.0.1", 40000), raise_server_exceptions=False)


class EightRequestTests(unittest.TestCase):
    """The real routes; what they do once let in is replaced or fails on an empty body, which is an answer too."""

    @classmethod
    def setUpClass(cls) -> None:
        from app.routers.projects import home_files as files
        from app.routers import secrets_env as secrets
        from app.routers import secrets as bff_secrets
        from app.agents.hermes import routes as profile_routes

        app = FastAPI()
        for module in (files, secrets, bff_secrets, profile_routes):
            app.include_router(module.router)
        cls.client = guarded(app)

    def setUp(self) -> None:
        patch = mock.patch.dict(os.environ, {"VSCODE_PROXY_URI": CODER})
        patch.start()
        self.addCleanup(patch.stop)
        for target in ("app.routers.secrets_env.load_env_entries", "app.routers.secrets_env.save_env_entries"):
            patch = mock.patch(target, return_value=[])
            patch.start()
            self.addCleanup(patch.stop)
        scope = mock.Mock(load=lambda: [{"key": "A_KEY", "value": "v"}], save=lambda entries: None)
        patch = mock.patch("app.routers.secrets.scopes.resolve_scope", return_value=scope)
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, method: str, path: str, headers: dict) -> tuple[int, str]:
        got = self.client.request(method, path, headers=headers, json=None if method == "GET" else {"items": []})
        return got.status_code, got.text

    def test_xo_swarm_and_programs_are_answered(self) -> None:
        for method, path in EIGHT:
            for name, headers in (("xo-swarm", SWARM), ("curl", PROGRAM)):
                with self.subTest(f"{method} {path} as {name}"):
                    status, text = self.ask(method, path, headers)
                    self.assertNotIn("not_for_pages", text)
                    self.assertNotEqual(status, 403, text)

    def test_key_values_are_given_to_xo_swarm_in_a_coder_workspace(self) -> None:
        for path in KEY_READS:
            with self.subTest(path):
                self.assertNotEqual(self.ask("GET", path, SWARM)[0], 403)

    def test_key_values_are_refused_to_that_name_outside_coder_or_with_a_port(self) -> None:
        with_port = {**SWARM, "host": f"{HOSTED}:5002"}
        for path in KEY_READS:
            with self.subTest(f"{path} with a port"):
                status, text = self.ask("GET", path, with_port)     # refused by its name, before the route's own check
                self.assertEqual((status, "answer under this name" in text), (403, True), text)
            with self.subTest(f"{path} without the variable"), mock.patch.dict(os.environ):
                del os.environ["VSCODE_PROXY_URI"]
                status, text = self.ask("GET", path, SWARM)
                self.assertEqual((status, "host_not_allowed" in text), (403, True), text)

    def test_every_page_is_refused(self) -> None:
        for method, path in EIGHT:
            pages = [OWN_PAGE, HOSTED_PAGE, OTHER_SITE, {"origin": FRONTEND, "sec-fetch-site": "same-site"}]
            if method == "GET":
                pages += [OWN_PAGE_GET, OTHER_SITE_GET, {"sec-fetch-site": "none"}]
            for headers in pages:
                with self.subTest(f"{method} {path} from {headers}"):
                    self.assertEqual(self.ask(method, path, headers)[0], 403)

    def test_another_spelling_is_refused_too(self) -> None:
        for path in ("/api/secrets/%65nv", "/api/secrets/A%5FKEY/reveal"):
            self.assertEqual(self.ask("GET", path, OWN_PAGE_GET)[0], 403)


class PageGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        app = FastAPI()

        @app.get("/api/thing")
        @app.get("/api/connectors/composio/callback")
        @app.get("/callback")
        @app.get("/health")
        def read() -> dict:
            return {"ok": True}

        @app.post("/api/thing")
        @app.post("/api/chat/chats/{chat}/attachments")
        async def write(request: Request) -> dict:
            return {"size": len(await request.body())}

        @app.get("/api/named/{name:path}")
        def named(name: str) -> dict:
            return {"name": name}

        @app.put("/api/save", dependencies=[Depends(ui_writer.require_ui_writer)])
        def save() -> dict:
            return {"saved": True}

        self.client = guarded(app)
        patch = mock.patch.object(ui_writer.writer_key, "matches", lambda got: got == KEY)
        patch.start()
        self.addCleanup(patch.stop)

    def test_reads_from_another_website_are_refused(self) -> None:
        for headers in (OTHER_SITE, OTHER_SITE_GET, {"sec-fetch-site": "same-site"}, {"origin": "null"},
                        {"origin": "http://localhost:8080", "sec-fetch-site": "same-site"}):
            with self.subTest(headers):
                got = self.client.get("/api/thing", headers=headers)
                self.assertEqual((got.status_code, got.json()["detail"]["code"]), (403, "cross_origin"))
                self.assertEqual(self.client.get("/health", headers=headers).status_code, 200)

    def test_other_reads_are_answered(self) -> None:
        for headers in (PROGRAM, SWARM, OWN_PAGE, OWN_PAGE_GET, HOSTED_PAGE, {"sec-fetch-site": "none"},
                        {"origin": FRONTEND, "sec-fetch-site": "same-site"},
                        {"sec-fetch-site": "same-site", "referer": f"{FRONTEND}/page"}):
            with self.subTest(headers):
                self.assertEqual(self.client.get("/api/thing", headers=headers).status_code, 200)

    def test_an_outside_sign_in_may_return(self) -> None:
        for path in ("/api/connectors/composio/callback", "/callback"):
            self.assertEqual(self.client.get(path, headers=OTHER_SITE_GET).status_code, 200)

    def test_odd_paths_are_refused_before_a_route_is_chosen(self) -> None:
        for path in ("/api/named/%2e%2e/thing", "/api/named/a/%2E/b", "/api/named/%252e%252e/x", "/api/named/a%23b"):
            with self.subTest(path):
                self.assertEqual(self.client.get(path).status_code, 400)
        self.assertEqual(self.client.get("/api/named/a..b/.xo/c%20d?path=../x").json(), {"name": "a..b/.xo/c d"})

    def test_a_pages_request_has_a_size_limit_and_a_programs_has_none(self) -> None:
        large = b"x" * (page_guard.MAX_BODY + 1)
        self.assertEqual(self.client.post("/api/thing", content=large, headers=OWN_PAGE).status_code, 413)
        self.assertEqual(self.client.post("/api/thing", content=large).status_code, 200)
        self.assertEqual(self.client.post("/api/chat/chats/c1/attachments", content=large, headers=OWN_PAGE).status_code,
                         200)

    def test_saving_needs_spaces_own_page_or_the_key(self) -> None:
        for headers in (OWN_PAGE, HOSTED_PAGE, {"x-xo-ui-writer": KEY},
                        {"x-forwarded-host": HOSTED, "origin": f"https://{HOSTED}", "sec-fetch-site": "same-origin"}):
            with self.subTest(headers):
                self.assertEqual(self.client.put("/api/save", headers=headers).status_code, 200)
        for headers in (PROGRAM, SWARM, OTHER_SITE, {"sec-fetch-site": "same-origin"},
                        {"origin": FRONTEND, "sec-fetch-site": "same-site"},
                        {"origin": FRONTEND, "sec-fetch-site": "same-origin"},
                        {"origin": "http://localhost:3999", "sec-fetch-site": "same-origin"},
                        {"x-xo-ui-writer": "0" * 64}):
            with self.subTest(headers):
                self.assertEqual(self.client.put("/api/save", headers=headers).status_code, 403)


class LogTests(unittest.TestCase):
    def test_coders_token_stays_out_of_the_log(self) -> None:
        guarded(FastAPI())
        for name in ("uvicorn.access", "uvicorn.error"):
            with self.assertLogs(name, "INFO") as seen:
                logging.getLogger(name).info('%s - "%s %s" %d', "1.2.3.4", "GET",
                                             "/api/x?a=1&coder_session_token=s3cret&b=2", 200)
                logging.getLogger(name).info('"%s"', "/api/x?coder_session_token=s3cret")
            self.assertNotIn("s3cret", "".join(seen.output))
            self.assertIn("a=1&b=2", seen.output[0])


if __name__ == "__main__":
    unittest.main()
