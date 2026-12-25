"""Which requests to save, delete or deploy count as Space's own page
(``page_guard.from_own_page``), with every guard in place.

Browsers send no ``Sec-Fetch-Site`` over plain http unless the page is on
localhost, so the page opened by IP address or by its computer's name is known
by ``Origin`` alone.
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.middleware.browser_guard import add_browser_write_guard, add_forwarding_middleware
from app.routers.shared import ui_writer
from app.middleware.page_guard import add_page_guard

BY_IP = "http://10.11.12.13:5002"
BY_NAME = "http://mybox:5002"
TRUSTED = "http://localhost:3000"
LISTED = ("http://box.lan:5002", "http://x.ts.net:5002")


class OwnPageTests(unittest.TestCase):
    @staticmethod
    def space(*allowed_origins: str) -> FastAPI:
        app = FastAPI()
        for method in ("PUT", "POST", "DELETE"):
            app.add_api_route("/api/change", lambda: {"changed": True}, methods=[method],
                              dependencies=[Depends(ui_writer.require_ui_writer)])
        add_page_guard(app)
        add_browser_write_guard(app, allowed_origins)
        add_forwarding_middleware(app)
        return app

    def setUp(self) -> None:
        self.app = self.space(TRUSTED)
        patch = mock.patch.object(ui_writer.writer_key, "matches", lambda presented: False)
        patch.start()
        self.addCleanup(patch.stop)

    def statuses(self, address: str, headers: dict[str, str], listens_on: str = "0.0.0.0",
                 peer: str = "10.11.12.99") -> set[int]:
        client = TestClient(self.app, base_url=address, client=(peer, 40000))
        with mock.patch.dict(os.environ, {"HOST": listens_on, "VSCODE_PROXY_URI": ""}):
            return {client.request(method, "/api/change", headers=headers).status_code
                    for method in ("PUT", "POST", "DELETE")}

    def assertAnswers(self, status: int, address: str, headers: dict[str, str], **kwargs) -> None:
        self.assertEqual(self.statuses(address, headers, **kwargs), {status}, (address, headers))

    def test_the_page_opened_by_ip_address(self) -> None:
        self.assertAnswers(200, BY_IP, {"origin": BY_IP})
        self.assertAnswers(200, "http://[fd00::1]:5002", {"origin": "http://[fd00::1]:5002"})

    def test_the_page_opened_by_computer_name(self) -> None:
        self.assertAnswers(200, BY_NAME, {"origin": BY_NAME})

    def test_the_page_opened_on_localhost_or_over_https(self) -> None:
        for address in ("http://localhost:5002", "https://space.example.com"):
            self.assertAnswers(200, address, {"origin": address, "sec-fetch-site": "same-origin"})

    def test_a_computer_name_while_space_listens_on_this_machine_only(self) -> None:
        self.assertAnswers(403, BY_NAME, {"origin": BY_NAME}, listens_on="127.0.0.1")

    def test_another_site(self) -> None:
        for address in (BY_IP, BY_NAME):
            for origin in ("http://other.example", "https://other.example", TRUSTED):
                self.assertAnswers(403, address, {"origin": origin})
            self.assertAnswers(403, address, {"origin": address, "sec-fetch-site": "cross-site"})

    def test_another_port_or_scheme_on_the_same_address(self) -> None:
        for origin in ("http://10.11.12.13:8080", "http://10.11.12.13", "https://10.11.12.13:5002"):
            self.assertAnswers(403, BY_IP, {"origin": origin})

    def test_a_name_that_is_not_this_networks(self) -> None:
        self.assertAnswers(403, "http://other.example:5002", {"origin": "http://other.example:5002"})

    def test_an_origin_of_null(self) -> None:
        self.assertAnswers(403, BY_IP, {"origin": "null"})

    def test_a_program(self) -> None:
        for address in (BY_IP, BY_NAME, "http://localhost:5002"):
            self.assertAnswers(403, address, {})

    def test_a_name_listed_in_allowed_origins(self) -> None:
        for address in LISTED:
            self.assertAnswers(403, address, {"origin": address})
        self.app = self.space(TRUSTED, *LISTED)
        for address in LISTED:
            self.assertAnswers(200, address, {"origin": address})
            self.assertAnswers(200, address, {"origin": address, "sec-fetch-site": "same-origin"})
            for site in ("same-site", "cross-site"):
                self.assertAnswers(403, address, {"origin": address, "sec-fetch-site": site})

    def test_a_listed_name_does_not_let_in_anything_but_itself(self) -> None:
        self.app = self.space(TRUSTED, *LISTED)
        listed, other = LISTED
        for origin in (other, TRUSTED, "http://box.lan:8080", "http://box.lan", "https://box.lan:8443",
                       "http://a.box.lan:5002", "null"):
            self.assertAnswers(403, listed, {"origin": origin})
        self.assertAnswers(403, listed, {})
        self.assertAnswers(403, "http://box.lan:8080", {"origin": listed})
        self.assertAnswers(403, BY_IP, {"origin": listed})

    def test_a_listed_name_through_a_proxy_on_this_machine(self) -> None:
        self.app = self.space(TRUSTED, *LISTED)
        listed, other = LISTED
        through = {"origin": listed, "x-forwarded-host": "box.lan:5002"}
        self.assertAnswers(200, "http://localhost:5002", through, peer="127.0.0.1")
        self.assertAnswers(200, "http://box.lan", through, peer="127.0.0.1")
        self.assertAnswers(403, "http://localhost:5002", through)       # not from this machine
        self.assertAnswers(403, "http://localhost:5002", {**through, "sec-fetch-site": "cross-site"}, peer="127.0.0.1")
        self.assertAnswers(403, "http://localhost:5002", {**through, "x-forwarded-host": "x.ts.net:5002"},
                           peer="127.0.0.1")
        # Another listed site's page naming itself in the header:
        self.assertAnswers(403, listed, {"origin": other, "x-forwarded-host": "x.ts.net:5002"}, peer="127.0.0.1")


if __name__ == "__main__":
    unittest.main()
