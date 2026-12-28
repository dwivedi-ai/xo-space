"""The pages Space serves at ``/`` (``app/routers/ui.py``, ``app/services/ui_build``):
which build, which files of it, and fetching the one this version names. The
builds here are made up; xo-coworker's files are never in this repo."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.paths import ENV_FILE
from app.routers import ui
from app.services import ui_build
from app.services.ui_build import NamedBuild, UiBuildError
from app.services.ui_build import install as installer

NEW, OLD = "a" * 12, "b" * 12
PAGE = {"accept": "text/html"}
SCRIPT = "export const hello = 1;\n" * 200


def make_build(folder: Path, version: str, **extra: str) -> Path:
    files = {"index.html": '<!DOCTYPE html><head><meta charset="utf-8"><link href="./css/app.css">'
                           '<a href="./elsewhere">x</a></head><script src="./js/boot.js"></script>' + version,
             "js/boot.js": SCRIPT + version, "css/app.css": "body{}", "favicon.svg": "<svg/>", **extra}
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (folder / ".build.json").write_text(json.dumps({"version": version, "files": sorted(files)}))
    return folder


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"QUIRQ_STATE_ROOT": str(self.base / "state")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(ui_build.DIR_ENV, None)


class ServedPageTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.dist = self.base / "coworker" / "dist"
        make_build(self.dist / NEW, NEW)
        make_build(self.dist / OLD, OLD)
        (self.dist / "current").write_text(f"{NEW}\n{OLD}\n")
        (self.dist / NEW / "secret.txt").write_text("not listed")
        os.environ[ui_build.DIR_ENV] = str(self.base / "coworker")
        app = FastAPI()

        @app.get("/health")
        def health() -> dict:
            return {"status": "healthy"}

        app.include_router(ui.router)
        app.router.routes.append(ui._Files())
        self.client = TestClient(app, base_url="http://localhost:5002")

    def test_a_browser_gets_the_page_and_a_program_the_status(self) -> None:
        page = self.client.get("/", headers=PAGE)
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'href="./v/{NEW}/css/app.css"', page.text)
        self.assertIn(f'src="./v/{NEW}/js/boot.js"', page.text)
        self.assertIn('href="./elsewhere"', page.text, "a link the build has no file for stays")
        self.assertIn(f'"./js/":"./v/{NEW}/js/"', page.text)
        self.assertEqual(page.headers["x-xo-ui-version"], NEW)
        self.assertEqual(page.headers["cache-control"], "no-cache")
        self.assertEqual(self.client.get("/").json(), {"status": "XO Space API running"})
        self.assertEqual(self.client.head("/").headers["x-xo-ui-version"], NEW)
        again = self.client.get("/", headers={**PAGE, "if-none-match": page.headers["etag"]})
        self.assertEqual(again.status_code, 304)

    def test_versioned_files_are_compressed_and_kept_for_good(self) -> None:
        got = self.client.get(f"/v/{NEW}/js/boot.js")
        self.assertEqual((got.status_code, got.text), (200, SCRIPT + NEW))
        self.assertEqual(got.headers["content-encoding"], "gzip")
        self.assertIn("immutable", got.headers["cache-control"])
        self.assertTrue(got.headers["content-type"].startswith("text/javascript"))
        plain = self.client.get(f"/v/{NEW}/js/boot.js", headers={"accept-encoding": "gzip;q=0"})
        self.assertNotIn("content-encoding", plain.headers)
        self.assertEqual(plain.text, SCRIPT + NEW)
        self.assertEqual(self.client.get("/js/boot.js").headers["cache-control"], "no-cache")

    def test_the_build_before_is_still_answered(self) -> None:
        self.assertEqual(self.client.get(f"/v/{OLD}/js/boot.js").text, SCRIPT + OLD)
        self.assertEqual(self.client.get(f"/v/{'c' * 12}/js/boot.js").status_code, 404)

    def test_only_listed_files_are_answered(self) -> None:
        (self.dist / NEW / "css" / "app.css").unlink()
        (self.dist / NEW / "css" / "app.css").symlink_to(self.dist / NEW / "secret.txt")
        for path in ("/secret.txt", f"/v/{NEW}/secret.txt", f"/v/{NEW}/.build.json", "/.build.json", "/js", "/js/",
                     f"/v/{NEW}/", f"/v/{NEW}/index.html", f"/v/{NEW}/%2e%2e/current", f"/v/{NEW}/js/%2e%2e/.build.json",
                     "/css/app.css", "/nothing"):
            with self.subTest(path):
                self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.post("/health").status_code, 405, "other addresses answer as without a UI")

    def test_another_build_is_served_without_a_restart(self) -> None:
        self.client.get("/", headers=PAGE)
        (self.dist / "current").write_text(f"{OLD}\n")
        self.assertEqual(self.client.head("/").headers["x-xo-ui-version"], OLD)

    def test_the_old_address_leads_to_the_page(self) -> None:
        for path, target in (("/space", "/"), ("/space/", "/"), ("/space/?project=x%20y", "/?project=x%20y")):
            got = self.client.get(path, follow_redirects=False)
            self.assertEqual((got.status_code, got.headers["location"]), (307, target))

    def test_without_a_build_the_page_says_what_to_do_and_programs_notice_nothing(self) -> None:
        os.environ[ui_build.DIR_ENV] = str(self.base / "<nowhere>")
        page = self.client.get("/", headers=PAGE)
        self.assertEqual(page.status_code, 503)
        self.assertIn("XO_UI_DIR=", page.text)
        self.assertIn(str(ENV_FILE), page.text)
        with mock.patch.dict(os.environ, {"XO_SPACE_SUPERVISED": "1"}):
            self.assertIn("/settings/space.env", self.client.get("/", headers=PAGE).text)
        self.assertNotIn("<nowhere>", page.text)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/js/boot.js").status_code, 404)

    def test_a_list_that_leads_out_of_the_build_is_refused(self) -> None:
        for name in ("../x", "/etc/passwd", ".env", "js/.hidden", "js//x", "..\\x"):
            with self.subTest(name):
                (self.dist / NEW / ".build.json").write_text(
                    json.dumps({"version": NEW, "files": ["index.html", name]}))
                with self.assertRaises(UiBuildError):
                    ui_build.read_build(self.dist / NEW)


class NamedBuildTests(_Base):
    def test_this_version_names_a_build(self) -> None:
        self.assertIsNotNone(ui_build.named())

    def test_a_download_needs_https_and_a_checksum(self) -> None:
        manifest = self.base / "ui-build.json"
        for url, sha256, kept in (("https://x.test/a", "0" * 64, True), ("https://x.test/a", None, False),
                                  ("http://x.test/a", "0" * 64, False)):
            manifest.write_text(json.dumps({"version": NEW, "commit": "c", "url": url, "sha256": sha256}))
            self.assertEqual(ui_build.named(manifest).url is not None, kept)
        manifest.write_text("[]")
        self.assertIsNone(ui_build.named(manifest))


class InstallTests(_Base):
    def archive(self, version: str, inside: str = "", leave_out: str = "") -> bytes:
        source = make_build(self.base / f"src-{version}{inside}{leave_out}", version)
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            for path in sorted(source.rglob("*")):
                name = path.relative_to(source).as_posix()
                if path.is_file() and name != leave_out:
                    tar.add(path, inside + name)
        return out.getvalue()

    def install(self, version: str, data: bytes, sha256: str | None = None) -> str:
        build = NamedBuild(version, "c", "https://x.test/ui.tar.gz", sha256 or hashlib.sha256(data).hexdigest())
        answer = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data)))
        with mock.patch.object(installer.httpx, "stream", lambda method, url, **_: answer.stream(method, url)):
            return installer.install(build)

    def test_installs_keeps_the_one_before_and_drops_older_ones(self) -> None:
        third = "c" * 12
        for version, inside in ((OLD, ""), (NEW, "xo-coworker/"), (third, "")):
            self.assertEqual(self.install(version, self.archive(version, inside)), version)
            self.assertEqual(ui_build.installed_version(), version)
        home = ui_build.builds_dir()
        self.assertEqual((home / "current").read_text().split(), [third, NEW])
        self.assertEqual(sorted(p.name for p in home.iterdir() if p.is_dir()), [NEW, third])

    def test_a_bad_download_leaves_the_ui_as_it_was(self) -> None:
        self.install(OLD, self.archive(OLD))
        good = self.archive(NEW)
        for name, version, data, sha256 in (
                ("checksum", NEW, good, "0" * 64),
                ("another build", "d" * 12, good, None),
                ("a file missing", NEW, self.archive(NEW, leave_out="css/app.css"), None),
                ("no archive", NEW, b"<html>", None),
                ("cut short", NEW, good[:-40], None),
                ("no build", NEW, gzip.compress(b""), None)):
            with self.subTest(name), self.assertRaises(UiBuildError):
                self.install(version, data, sha256)
            self.assertEqual(ui_build.installed_version(), OLD)
        self.assertEqual([p.name for p in ui_build.builds_dir().iterdir() if p.is_dir()], [OLD])

    def test_a_build_without_a_download_says_so(self) -> None:
        with self.assertRaisesRegex(UiBuildError, "XO_UI_DIR"):
            installer.install(NamedBuild(NEW, "c", None, None))


if __name__ == "__main__":
    unittest.main()
