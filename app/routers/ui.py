"""Space's web pages: xo-coworker's built files, served at ``/``.

``app.services.ui_build`` says which build and where it is. This module only
answers for it:

- ``/`` is the page. Its links are written to ``/v/<version>/…``, so a browser
  may keep those files for good and a new build never mixes with an old one.
  A caller that doesn't ask for a web page gets the short JSON status, which is
  how the plugins and health checks find Space.
- ``/v/<version>/<file>`` and ``/<file>`` answer for the files the build lists,
  and for nothing else.
- Four addresses Space has outside ``/api`` also answer under it, because the
  pages ask for everything there.
- ``/space`` was the address of the UI before this one: it leads to ``/``.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import html
import mimetypes
import os
import re
import threading
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Match, Route

from app.core.paths import ENV_FILE
from app.core import background, supervised
from app.services import ui_build
from app.core.storage.paths import quirq_state_dir
from app.services.ui_build import Build, UiBuildError

_FOREVER = "public, max-age=31536000, immutable"
_CHECK_EACH_TIME = "no-cache"
_COMPRESSED_TYPES = ("text/", "application/json", "application/javascript", "application/xml", "image/svg+xml")
_COMPRESS_FROM = 1024
_LOCAL_LINK = re.compile(r'(\b(?:href|src)=")\./([^"?#]+)(?=")')
_CHARSET, _HEAD = re.compile(r"<meta charset=[^>]*>"), re.compile(r"<head[^>]*>")

router = APIRouter(tags=["ui"], include_in_schema=False)


# ── which build ──────────────────────────────────────────────────────────────

_selected: tuple[object, list[Build]] | None = None


def _stamp(folder: Path) -> tuple:
    """Changes when another build is selected."""
    found = [str(folder)]
    for name in ("current", ".build.json"):
        try:
            st = os.stat(folder / name)
        except OSError:
            continue
        found.append((name, st.st_ino, st.st_mtime_ns, st.st_size))
    return tuple(found)


def builds() -> list[Build]:
    """The builds served now, the current one first. Raises :class:`UiBuildError`."""
    global _selected
    folder = ui_build.folder()
    stamp = _stamp(folder)
    known = _selected
    if known is None or known[0] != stamp:
        known = (stamp, ui_build.selected(folder))
        _selected = known
        threading.Thread(target=_compress_all, args=(known[1][0],), name="ui-compress", daemon=True).start()
    return known[1]


# ── files ────────────────────────────────────────────────────────────────────

_compressed: dict[str, tuple[tuple, bytes]] = {}


def _type_of(path: Path) -> str:
    kind = {".mjs": "text/javascript", ".js": "text/javascript", ".woff2": "font/woff2"}.get(path.suffix)
    return kind or mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _compress(path: Path, st: os.stat_result) -> bytes:
    key, stamp = str(path), (st.st_ino, st.st_mtime_ns, st.st_size)
    found = _compressed.get(key)
    if found is None or found[0] != stamp:
        found = stamp, gzip.compress(path.read_bytes(), 6, mtime=0)
        _compressed[key] = found
    return found[1]


def _worth_compressing(path: Path, st: os.stat_result) -> bool:
    return st.st_size >= _COMPRESS_FROM and _type_of(path).startswith(_COMPRESSED_TYPES)


def _compress_all(build: Build) -> None:
    """Compress a new build once, ahead of its first visit, and forget the builds that went."""
    for key in [key for key in list(_compressed) if not Path(key).is_relative_to(build.folder.parent)]:
        _compressed.pop(key, None)
    for name in sorted(build.files):
        path = build.folder / name
        try:
            st = path.stat()
            if _worth_compressing(path, st):
                _compress(path, st)
        except OSError:
            continue


def _takes_gzip(request: Request) -> bool:
    for part in request.headers.get("accept-encoding", "").lower().split(","):
        name, _, quality = part.strip().partition(";")
        if name.strip() in ("gzip", "*"):
            return not re.fullmatch(r"\s*q=0(?:\.0*)?\s*", quality)
    return False


def _file(request: Request, build: Build, name: str, cache: str) -> Response:
    """One listed file; the caller has checked that the build lists it."""
    path = build.folder / name
    try:
        if path.resolve(strict=True) != build.folder.resolve() / name or not path.is_file():
            raise FileNotFoundError(name)       # a link: it may lead anywhere
        st = path.stat()
        headers = {"Cache-Control": cache, "Vary": "Accept-Encoding", "X-Content-Type-Options": "nosniff"}
        if not (_worth_compressing(path, st) and _takes_gzip(request)):
            return FileResponse(path, media_type=_type_of(path), headers=headers, stat_result=st)
        headers["ETag"] = f'"{st.st_mtime_ns:x}-{st.st_size:x}-gz"'
        if request.headers.get("if-none-match") == headers["ETag"]:
            return Response(status_code=304, headers=headers)
        return Response(_compress(path, st), media_type=_type_of(path), headers={**headers, "Content-Encoding": "gzip"})
    except OSError:
        return Response("Not found", status_code=404, media_type="text/plain")


class _Files(Route):
    """A route for exactly the files the current build lists (and any address
    under ``/v/``), so every other address answers as it would without a UI."""

    def __init__(self) -> None:
        super().__init__("/{ui_file:path}", self._answer, methods=["GET"], include_in_schema=False)

    def matches(self, scope):
        if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD"):
            return Match.NONE, {}
        name = scope["path"].lstrip("/")
        if not name.startswith("v/"):
            try:
                if name == "index.html" or name not in builds()[0].files:
                    return Match.NONE, {}
            except UiBuildError:
                return Match.NONE, {}
        return super().matches(scope)

    @staticmethod
    def _answer(request: Request) -> Response:
        name = request.path_params["ui_file"]
        try:
            found = builds()
        except UiBuildError:
            return Response("Not found", status_code=404, media_type="text/plain")
        if not name.startswith("v/"):
            return _file(request, found[0], name, _CHECK_EACH_TIME)
        version, _, name = name.removeprefix("v/").partition("/")
        build = next((build for build in found if build.version == version), None)
        if build is None or name == "index.html" or name not in build.files:
            return Response("Not found", status_code=404, media_type="text/plain")
        return _file(request, build, name, _FOREVER)


# ── the page ─────────────────────────────────────────────────────────────────

_NOT_THERE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>XO Space</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:36rem;margin:15vh auto;padding:0 1.5rem;color:#222;background:#fff}}
@media(prefers-color-scheme:dark){{body{{color:#ddd;background:#141414}}}}</style></head>
<body><h1>XO Space is running, but its pages aren't installed</h1>
<p>{reason}</p>
<p>To add them, build xo-coworker, put <code>XO_UI_DIR=/full/path/to/xo-coworker</code> in
<code>{env_file}</code> and restart Space. Then reload this page.</p></body></html>"""


def _with_versioned_links(page: str, build: Build) -> str:
    base = f"./v/{build.version}/"
    page = _LOCAL_LINK.sub(lambda m: f"{m[1]}{base}{m[2]}" if m[2] in build.files else m[0], page)
    # Scripts in the page itself import from "./js/"; the map sends those to the same version.
    head = (f'<meta name="xo-ui-version" content="{build.version}">'
            f'<script type="importmap">{{"imports":{{"./js/":"{base}js/"}}}}</script>')
    at = _CHARSET.search(page) or _HEAD.search(page)
    return page[:at.end()] + head + page[at.end():] if at else head + page


def _env_file() -> str:
    """Where ``XO_UI_DIR`` goes: a checkout reads its ``.env``, an install from a download its ``space.env``."""
    return str(quirq_state_dir() / "settings" / "space.env" if supervised.on() else ENV_FILE)


def _page(request: Request) -> Response:
    try:
        build = builds()[0]
        text = (build.folder / "index.html").read_text(encoding="utf-8")
    except (UiBuildError, OSError) as exc:
        reason = str(exc) if isinstance(exc, UiBuildError) else "The page's file couldn't be read."
        return HTMLResponse(_NOT_THERE.format(reason=html.escape(reason), env_file=html.escape(_env_file())), status_code=503,
                            headers={"Cache-Control": "no-store", "Vary": "Accept"})
    body = _with_versioned_links(text, build).encode("utf-8")
    headers = {"Cache-Control": _CHECK_EACH_TIME, "X-XO-UI-Version": build.version, "Vary": "Accept, Accept-Encoding",
               "ETag": f'"{hashlib.sha256(body).hexdigest()[:16]}"'}
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    if _takes_gzip(request):
        body, headers["Content-Encoding"] = gzip.compress(body, 6, mtime=0), "gzip"
    return Response(body, media_type="text/html; charset=utf-8", headers=headers)


@router.get("/")
def root(request: Request) -> Response:
    """The page for a browser; the JSON status for any other caller."""
    if "text/html" in request.headers.get("accept", ""):
        return _page(request)
    return JSONResponse({"status": "XO Space API running"}, headers={"Vary": "Accept"})


@router.head("/")
def root_head(request: Request) -> Response:
    """The page's headers: an open page asks which version is served now."""
    return _page(request)


@router.get("/index.html")
def index(request: Request) -> Response:
    return _page(request)


@router.get("/space")
@router.get("/space/")
def old_address(request: Request) -> Response:
    return RedirectResponse(f"/?{request.url.query}" if request.url.query else "/", status_code=307)


# ── start-up ─────────────────────────────────────────────────────────────────


async def _fetch_missing() -> None:
    from app.services.ui_build.install import install

    try:
        version = await asyncio.to_thread(install)
        print(f"   UI: build {version} installed")
    except (UiBuildError, OSError) as exc:
        print(f"⚠️ UI: {exc}")


def start() -> None:
    """Say which UI is served and, when this version of Space names another
    build than the one installed (an update by hand), fetch it."""
    if ui_build.folder() == ui_build.builds_dir():
        named = ui_build.named()
        if named and named.url and ui_build.installed_version() != named.version:
            print(f"   UI: fetching build {named.version} in the background")
            background.register("ui build", asyncio.create_task(_fetch_missing()), finishes_by_design=True)
            return
    try:
        print(f"   UI: serving build {builds()[0].version} from {ui_build.folder()}")
    except UiBuildError as exc:
        print(f"⚠️ UI: {exc}")


def add_ui(app) -> None:
    """Add the pages. Call after every other router, so no file can hide a route."""
    from app.routers.space import space_server_status, space_setup_status
    from app.routers.agents.models_status import models_status
    from app.routers.space_files import sessions_json

    for path, answer in (("/api/models/status", models_status), ("/api/space/setup/status", space_setup_status),
                         ("/api/space/server/status", space_server_status), ("/api/xo/sessions.json", sessions_json)):
        router.add_api_route(path, answer, methods=["GET"])
    app.include_router(router)
    app.router.routes.append(_Files())
