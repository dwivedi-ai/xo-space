"""What a web page may ask of Space, beyond the rules for writes and host names.

``app.middleware.browser_guard`` decides which names Space answers under and which
pages may change things. xo-coworker's own server also stood between its
pages and Space; now that Space serves the pages itself, it refuses here what
that server refused:

- reading ``/api`` from another website (:class:`PageGuard`);
- a path that spells ``.``, ``..`` or ``#``, and a page's request that is too large;
- eight requests that only programs and xo-swarm's server use
  (:func:`refuse_pages`, declared by those routes);
- saving, deleting and deploying unless Space's own page asked
  (:func:`from_own_page`, asked by ``app.routers.shared.ui_writer``).

A page's request is known by ``Origin`` or ``Sec-Fetch-Site``.
``Sec-Fetch-Mode`` doesn't count: Node adds it to every request. These checks
work together with ``browser_guard``'s rule for host names.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.middleware.browser_guard import TRUSTED_ORIGINS_KEY, sent_from_listed_address, write_allowed

#: Where an outside sign-in sends the browser back to, under ``/api``.
_SIGN_IN_RETURNS = frozenset({"/api/connectors/composio/callback"})
_ATTACHMENT = re.compile(r"/api/chat/chats/[^/]+/attachments")
_MIB = 1 << 20
MAX_BODY = _MIB
#: Above the route's own 25 MB limit, so its clearer answer is the one given.
MAX_ATTACHMENT_BODY = 25 * _MIB + (64 << 10)
#: Coder's proxy accepts its session token in the query, where a log would keep it.
_CODER_TOKEN = re.compile(r"(?i)(?<=[?&])coder_session_token=[^&\s\"]*&?")


def asked_by_page(request: Request) -> bool:
    return "origin" in request.headers or "sec-fetch-site" in request.headers


def refuse_pages(request: Request) -> None:
    """Dependency of the routes no page may use."""
    if asked_by_page(request):
        raise HTTPException(status_code=403, detail={
            "code": "not_for_pages",
            "message": "This address is for programs, not for web pages.",
        })


def from_own_page(request: Request) -> bool:
    """Whether a page Space served sent this: its ``Origin``, which a browser
    adds to every save and delete, is the address the request was sent to.

    ``Sec-Fetch-Site`` may be missing: browsers leave it out over plain http
    unless the page is on localhost, so it is missing when Space is opened by
    IP address or by its computer's name. When it is there, it has to say
    ``same-origin``.

    Over plain http that address is localhost, an IP address or a name of the
    own network, or a name listed in ``ALLOWED_ORIGINS`` (``http://box.lan:5002``).
    A listed site at another address than the request's isn't Space's own page.
    """
    if "origin" not in request.headers:
        return False
    # No trusted origins here: being listed isn't enough, it has to be the address itself.
    return write_allowed(request, frozenset()) or sent_from_listed_address(request)


def _origin_of(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    return f"{parts.scheme}://{parts.netloc}".lower()


def read_allowed(request: Request) -> bool:
    """Whether a read of ``/api`` may be answered: to Space's own pages, to a
    program, to an address someone typed, and to the sites in ``ALLOWED_ORIGINS``."""
    trusted = request.scope.get(TRUSTED_ORIGINS_KEY, frozenset())
    if "origin" in request.headers:
        return write_allowed(request, trusted)
    if request.headers.get("sec-fetch-site") in (None, "same-origin", "none"):
        return True
    # A picture or a link on a trusted site names it in Referer only.
    return _origin_of(request.headers.get("referer", "")) in trusted


def _odd_path(scope: Scope) -> bool:
    """``.`` or ``..`` as a part of the path, or ``#``, however it is spelled."""
    raw = scope.get("raw_path") or scope["path"].encode("utf-8", "surrogateescape")
    path = unquote(unquote(raw.split(b"?", 1)[0].decode("latin-1")))
    return "#" in path or any(part in (".", "..") for part in path.split("/"))


def _too_large(request: Request) -> str | None:
    """Why this page's request is too large, or None."""
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        length = 0
    if request.method == "POST" and _ATTACHMENT.fullmatch(request.scope["path"]):
        return "A file may be at most 25 MB." if length > MAX_ATTACHMENT_BODY else None
    return "This request is too large." if length > MAX_BODY else None


class PageGuard:
    """The checks on every ``/api`` request. Runs inside
    ``BrowserWriteGuard``, which records the trusted origins it reads."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    def _refusal(scope: Scope) -> tuple[int, str, str] | None:
        if _odd_path(scope):
            return 400, "bad_target", "An address under /api can't contain '.', '..' or '#' as a part of its path."
        request = Request(scope)
        if (request.method in ("GET", "HEAD") and scope["path"] not in _SIGN_IN_RETURNS
                and not read_allowed(request)):
            return 403, "cross_origin", ("Another website asked for this, so Space refused it. To let a site read "
                                         "from Space, add its origin to ALLOWED_ORIGINS.")
        if asked_by_page(request):
            large = _too_large(request)
            if large:
                return 413, "too_large", large
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and (scope["path"] == "/api" or scope["path"].startswith("/api/")):
            refusal = self._refusal(scope)
            if refusal is not None:
                status, code, message = refusal
                await JSONResponse({"detail": {"code": code, "message": message}},
                                   status_code=status)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class _WithoutCoderToken(logging.Filter):
    """Takes Coder's session token out of the server's request lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_CODER_TOKEN.sub("", arg) if isinstance(arg, str) else arg for arg in record.args)
        return True


def add_page_guard(app) -> None:
    """Install the checks. Call before ``add_browser_write_guard``, so they run inside it."""
    app.add_middleware(PageGuard)
    for name in ("uvicorn.access", "uvicorn.error"):        # requests, and WebSocket handshakes
        logger = logging.getLogger(name)
        if not any(isinstance(found, _WithoutCoderToken) for found in logger.filters):
            logger.addFilter(_WithoutCoderToken())
