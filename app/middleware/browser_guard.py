"""Which browser requests may change things in Space.

Every POST/PUT/PATCH/DELETE passes :class:`BrowserWriteGuard` (installed by
server.py through :func:`add_browser_write_guard`), so another website cannot
use the user's browser to write files, secrets or settings. Routes that run
programs or control the server additionally require a same-machine connection
(:func:`is_local_mutation`). Two attacks matter:

- Cross-site requests: a page elsewhere submits a simple POST (a form, a
  multipart upload), which needs no CORS preflight. The browser labels it
  (``Sec-Fetch-Site``, ``Origin``) and the labels do not match this server.
- DNS rebinding: an attacker's hostname resolves to 127.0.0.1, so its page is
  same-origin with this server and the labels do match. Only the hostname
  tells it apart.

A write is accepted when:

- it carries no ``Origin`` and no cross-site ``Sec-Fetch-Site``: a CLI, an
  agent, or another app's server-side proxy, not a browser page; or
- its ``Origin`` is an entry of the CORS allow list (``ALLOWED_ORIGINS``), a
  frontend this API already trusts to read its responses. A ``*`` entry never
  counts here; or
- its ``Origin`` is the address the request was sent to (:func:`origin_allowed`);
  or
- it came through a proxy on this machine (TCP peer is loopback) and its
  ``Origin`` is the address in ``X-Forwarded-Host``: a frontend's own server
  proxying to Space, e.g. Next.js rewrites, which set ``Host`` to the target
  and ``X-Forwarded-Host`` to the host the browser used. A page cannot add that
  header to a cross-site request without a CORS preflight, and a remote caller
  is not a loopback peer.

"The address it was sent to" must also be one rebinding cannot reach:

- ``localhost`` or an IP literal (rebinding needs a DNS name), or, while Space
  listens on the network, a name only that network can give out
  (:func:`names_own_network`), compared by scheme, host and port; or
- an ``https`` hostname. The server listens on plain http, so an https Origin
  means the browser reached a TLS-terminating proxy that answers for that name
  (e.g. a Coder app URL). A rebinding page cannot produce one: its browser
  would attempt TLS against the plain-http port. The addressed host must carry
  no port or the Origin's port. The request's own scheme is not consulted for
  hostnames, because it comes from ``X-Forwarded-Proto``, which a page can set.

WebSockets are not writes and pass the guard untouched (a handshake is a GET,
and browsers apply no CORS to it), so a route that accepts one checks the
handshake itself with :func:`websocket_allowed`, under the same rules.

Every request, a read or a WebSocket too, must also be sent to a name Space
answers under (:class:`HostGuard`, :func:`host_allowed`). :func:`_is_address` is
the one place that says which names count like an address.

"Loopback peer" means the TCP connection, not ``request.client``. A proxy on
the same machine (the Coder agent) connects from 127.0.0.1 and sends
``X-Forwarded-For``; uvicorn's proxy-header handling would overwrite
``scope["client"]`` with that before the app runs. So server.py starts uvicorn
with ``proxy_headers=False`` and calls :func:`add_forwarding_middleware`, which
records the TCP peer and then applies the same forwarding inside the app:
the rest of the app still sees the forwarded client and scheme.
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Iterable
from urllib.parse import urlsplit

from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

_LOOPBACK_PEERS = ("127.0.0.1", "::1", "localhost")
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Scope key holding the TCP peer as the server reported it, before forwarding.
TRANSPORT_CLIENT_KEY = "xo.transport_client"
# Scope key holding the trusted origins, so a route that has to judge an origin
# itself (a WebSocket, see :func:`websocket_allowed`) uses the same list.
TRUSTED_ORIGINS_KEY = "xo.trusted_origins"

REFUSED_DETAIL = (
    "Space refused this change: it came from another website, or from Space opened under an address it doesn't "
    "save under. If you trust the address your browser shows, add it to ALLOWED_ORIGINS."
)


NAME_REFUSED_DETAIL = (
    "Space doesn't answer under this name. Open Space as localhost, by its IP address or by its computer's "
    "name, or add this address to ALLOWED_ORIGINS."
)


class RecordTransportClient:
    """Copy ``scope["client"]`` aside before any proxy-header rewrite."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            scope[TRANSPORT_CLIENT_KEY] = scope.get("client")
        await self.app(scope, receive, send)


def add_forwarding_middleware(app) -> None:
    """Apply proxy headers inside the app, after recording the TCP peer.

    Pair with ``uvicorn.run(..., proxy_headers=False)``. Trusts the same hosts
    uvicorn would (``FORWARDED_ALLOW_IPS``, default 127.0.0.1).
    """
    app.add_middleware(ProxyHeadersMiddleware,
                       trusted_hosts=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"))
    app.add_middleware(RecordTransportClient)  # added last, so it runs first


def is_loopback_peer(request: Request) -> bool:
    # Without the recorder (a bare test app) the scope client is the TCP peer;
    # if uvicorn rewrote it anyway, this fails closed.
    client = request.scope.get(TRANSPORT_CLIENT_KEY, request.scope.get("client"))
    host = client[0] if client else ""
    return host in _LOOPBACK_PEERS


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _is_localhost_or_ip(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


_HOSTNAME = re.compile(r"[a-z0-9_](?:[a-z0-9_.-]*[a-z0-9_])?")
#: Endings kept for private networks. A new one needs its reason here.
_NETWORK_ENDINGS = (
    ".internal",        # reserved for private networks, never delegated (ICANN, 2024)
    ".local",           # answered by the devices on the network itself (mDNS, RFC 6762)
    ".home.arpa",       # reserved for home networks (RFC 8375)
)


#: Endings private networks use without being reserved for them: Space answers
#: under them and never counts them as an address.
_ANSWERED_ENDINGS = (
    # Used on private networks (RFC 6762, appendix G). Some are applied for as
    # public endings: before a release, drop any that IANA's root zone lists.
    ".corp", ".home", ".intranet", ".lan", ".private",
    # Tailscale's own names: it gives each the address of that machine, or of
    # its relays, and lets nobody add a record.
    ".ts.net",
)


def names_own_network(host: str) -> bool:
    """A name only the person's own network can give out: without a dot
    (``mybox``, a container called ``space``), or one of ``_NETWORK_ENDINGS``."""
    return bool(_HOSTNAME.fullmatch(host)) and ("." not in host or host.endswith(_NETWORK_ENDINGS))


def listens_on_network() -> bool:
    """Whether ``HOST`` lets other devices connect; unset, it is loopback."""
    host = os.environ.get("HOST", "").strip().lower() or "127.0.0.1"
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host != "localhost"


def _is_address(host: str) -> bool:
    """A host that counts as this server's address for pages' writes,
    WebSockets and guarded reads. A name of the own network does only while
    Space listens on that network."""
    return _is_localhost_or_ip(host) or (names_own_network(host) and listens_on_network())


def _parse_origin(origin: str) -> tuple[str, str, int] | None:
    """``(scheme, host, port)`` of a well-formed http(s) Origin, else None."""
    if any(char.isspace() for char in origin):
        return None
    try:
        parsed = urlsplit(origin)
        host = parsed.hostname
        if (parsed.scheme not in {"http", "https"} or not host
                or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment):
            return None
        port = parsed.port if parsed.port is not None else _default_port(parsed.scheme)
    except ValueError:
        return None
    return parsed.scheme, host, port


def _names_address(origin: tuple[str, str, int], host: str | None, port: int | None, scheme: str) -> bool:
    """The Origin is the address ``host[:port]`` and not one rebinding can reach."""
    origin_scheme, origin_host, origin_port = origin
    if origin_host != host:
        return False
    if _is_address(origin_host):
        return (origin_scheme, origin_port) == (scheme, port if port is not None else _default_port(scheme))
    return origin_scheme == "https" and port in (None, origin_port)


def _same_origin_fetch(request: Request) -> bool:
    fetch_site = request.headers.get("sec-fetch-site")
    return fetch_site is None or fetch_site == "same-origin"


def origin_allowed(request: Request) -> bool:
    """True for a caller without an Origin, or a browser request rebinding cannot forge."""
    if not _same_origin_fetch(request):
        return False
    origin = request.headers.get("origin")
    if origin is None:
        return True
    parsed = _parse_origin(origin)
    if parsed is None:
        return False
    try:
        port = request.url.port
    except ValueError:
        return False
    return _names_address(parsed, request.url.hostname, port, request.url.scheme)


def _forwarded_address(request: Request) -> tuple[str, int | None] | None:
    """Host and port from ``X-Forwarded-Host`` (the first entry), else None."""
    value = request.headers.get("x-forwarded-host", "").split(",", 1)[0].strip()
    if not value or any(char.isspace() for char in value):
        return None
    try:
        parts = urlsplit("//" + value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host or parts.path or parts.query or parts.fragment or parts.username is not None:
        return None
    return host, port


def _proxied_origin_allowed(request: Request) -> bool:
    """A same-machine proxy's request whose Origin is the host the browser used."""
    if not is_loopback_peer(request) or not _same_origin_fetch(request):
        return False
    addressed = _forwarded_address(request)
    parsed = _parse_origin(request.headers.get("origin", ""))
    if addressed is None or parsed is None:
        return False
    return _names_address(parsed, addressed[0], addressed[1], request.url.scheme)


def _trusted_write_origins(origins: Iterable[str]) -> frozenset[str]:
    """CORS allow-list entries as browsers serialise an Origin; ``*`` and ``null`` never count."""
    normalized = (origin.strip().rstrip("/").lower() for origin in origins)
    return frozenset(origin for origin in normalized if origin and origin not in {"*", "null"})


def write_allowed(request: Request, trusted_origins: frozenset[str]) -> bool:
    """Whether a POST/PUT/PATCH/DELETE may reach its route (see the module docstring)."""
    origin = request.headers.get("origin")
    if origin is None:
        return _same_origin_fetch(request)
    if origin.strip().rstrip("/").lower() in trusted_origins:
        return True
    return origin_allowed(request) or _proxied_origin_allowed(request)


def sent_from_listed_address(request: Request) -> bool:
    """Whether the ``Origin`` is an entry of the trusted origins *and* exactly
    the address (scheme, host and port) the request was sent to, directly or
    through a proxy on this machine: Space itself, opened under a name the
    person listed. A trusted site at any other address isn't that."""
    origin = request.headers.get("origin", "").strip().rstrip("/").lower()
    parsed = _parse_origin(origin)
    if (parsed is None or origin not in request.scope.get(TRUSTED_ORIGINS_KEY, frozenset())
            or not _same_origin_fetch(request)):
        return False
    try:
        host, addresses = request.url.hostname or "", [(request.url.hostname, request.url.port)]
    except ValueError:
        return False
    forwarded = _forwarded_address(request) if is_loopback_peer(request) else None
    # A proxy sends its target as Host, or the name the browser used. Under any
    # other name, X-Forwarded-Host is a trusted site's page naming itself.
    if forwarded is not None and (_is_localhost_or_ip(host) or host == forwarded[0]):
        addresses.append(forwarded)
    scheme = request.url.scheme
    return any(parsed == (scheme, name, port if port is not None else _default_port(scheme))
               for name, port in addresses)


class BrowserWriteGuard:
    """Refuse cross-site browser writes on every route before the route runs."""

    def __init__(self, app: ASGIApp, trusted_origins: Iterable[str] = ()) -> None:
        self.app = app
        self.trusted_origins = _trusted_write_origins(trusted_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            scope[TRUSTED_ORIGINS_KEY] = self.trusted_origins
        if (scope["type"] == "http" and scope["method"] in _WRITE_METHODS
                and not write_allowed(Request(scope), self.trusted_origins)):
            await JSONResponse({"detail": REFUSED_DETAIL}, status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def add_browser_write_guard(app, trusted_origins: Iterable[str]) -> None:
    """Guard every name and every write. Call before :func:`add_forwarding_middleware`,
    so the TCP peer is recorded (outermost) before these run."""
    app.add_middleware(HostGuard)       # inside the write guard, which records the trusted origins it reads
    app.add_middleware(BrowserWriteGuard, trusted_origins=list(trusted_origins))


_HTTP_SCHEME = {"ws": "http", "wss": "https"}


def websocket_allowed(websocket: HTTPConnection) -> bool:
    """Whether a WebSocket handshake may reach its route.

    Browsers apply neither CORS nor the same-origin policy to WebSockets, and
    the handshake is a GET, so :class:`BrowserWriteGuard` never sees it: a
    page on any site could otherwise open a socket to this server (cross-site
    WebSocket hijacking). A route that accepts one asks this first. The rules
    are :func:`write_allowed`'s, judged on the handshake as the HTTP request
    it is (a ``ws``/``wss`` URL is compared as ``http``/``https``), plus
    ``Origin: null`` (sandboxed frames, ``file:`` pages) is always refused.
    """
    origin = websocket.headers.get("origin")
    if origin is not None and origin.strip().lower() == "null":
        return False
    scope = dict(websocket.scope)
    scope["type"] = "http"
    scope["method"] = "GET"
    scope["scheme"] = _HTTP_SCHEME.get(scope.get("scheme", "ws"), scope.get("scheme", "http"))
    trusted = scope.get(TRUSTED_ORIGINS_KEY, frozenset())
    return write_allowed(Request(scope), trusted)


#: Coder's template for its app URLs (``https://{{port}}--<agent>--<workspace>
#: --<owner>.<domain>``), set in every workspace: this server's own Coder
#: hosts are read from it, so nothing needs configuring there.
CODER_PROXY_ENV = "VSCODE_PROXY_URI"
_PORT_SLOT = "{{port}}"


def coder_host_suffix(template: str | None = None) -> str | None:
    """The part of this workspace's Coder app hosts after the port label
    (``--main--ws--me.coder.example.com``), or None outside Coder."""
    value = template if template is not None else os.environ.get(CODER_PROXY_ENV, "")
    try:
        host = (urlsplit(value).hostname or "").lower()
    except ValueError:
        return None
    if not host.startswith(_PORT_SLOT.lower()) or "." not in host:
        return None
    suffix = host[len(_PORT_SLOT):]
    return suffix if suffix.startswith("--") or suffix.startswith(".") else None


def _short_coder_suffix(suffix: str) -> str | None:
    """The same hosts without the agent's name (``--ws--me.coder.example.com``),
    which Coder also answers under. Only from the full form: anything shorter
    would name another workspace."""
    label, dot, domain = suffix.partition(".")
    parts = label.split("--")                                   # "", agent, workspace, owner
    return f"--{parts[2]}--{parts[3]}{dot}{domain}" if len(parts) == 4 and not parts[0] and all(parts[1:]) else None


def _addressed(request: Request) -> tuple[str, int | None] | None:
    """Host and port the request was sent to, else None."""
    try:
        host, port = request.url.hostname, request.url.port
    except ValueError:
        return None
    host = (host or "").lower().rstrip(".")
    return (host, port) if host else None


def host_allowed(request: Request) -> bool:
    """Whether Space answers at all under the name this request was sent to:

    - what :func:`read_host_allowed` lets in;
    - a name of the person's own network, whatever Space listens on, or one
      of ``_ANSWERED_ENDINGS``;
    - a name a browser reached through an https proxy in front of Space
      (``Sec-Fetch-Site``, or an ``Origin`` that may write here);
    - a name without a port, which is how a program calls through a proxy,
      unless Space itself listens on 80 or 443.

    To be let in is the least a name can get: writes, sockets, project files
    and stored keys each have their own, narrower check.
    """
    if read_host_allowed(request):
        return True
    addressed = _addressed(request)
    if addressed is None:
        return False
    host, port = addressed
    if not _HOSTNAME.fullmatch(host):
        return False
    if names_own_network(host) or host.endswith(_ANSWERED_ENDINGS):
        return True
    if "sec-fetch-site" in request.headers:
        return True
    if "origin" in request.headers and write_allowed(request, request.scope.get(TRUSTED_ORIGINS_KEY, frozenset())):
        return True
    own_port = (request.scope.get("server") or (None, None))[1]
    return port is None and own_port not in (None, 80, 443)


class HostGuard:
    """Refuse every request sent to a name Space doesn't answer under."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        seen = scope if scope["type"] == "http" else {**scope, "type": "http", "method": "GET", "scheme": "http"}
        if host_allowed(Request(seen)):
            await self.app(scope, receive, send)
        elif scope["type"] == "http":
            await JSONResponse({"detail": NAME_REFUSED_DETAIL}, status_code=403)(scope, receive, send)
        else:
            await receive()                                     # the handshake; closing it unaccepted answers 403
            await send({"type": "websocket.close", "code": 1008, "reason": "name not allowed"})


def read_host_allowed(request: Request) -> bool:
    """Whether a read of private content (a project's files) may be answered
    for the address this request was sent to.

    Reads pass :class:`BrowserWriteGuard` untouched, and a DNS-rebinding page
    is same-origin with this server, so it can GET what it likes and read the
    answer; only the ``Host`` it was sent to tells it apart. So the hosts are
    an exact list (owner's choice, 5 Nov 2026):

    - ``localhost``, ``*.localhost`` or an IP literal (rebinding needs a name;
      a same-machine proxy such as the coworker UI's sets Host to the
      upstream address), and what :func:`_is_address` counts like one;
    - a host:port that an entry of the CORS allow list (``ALLOWED_ORIGINS``)
      names, which this API already trusts with its answers;
    - this workspace's own Coder app hosts (one label, then the suffix of
      ``VSCODE_PROXY_URI``, with or without the agent's name), without a port.

    Any other name is refused, whatever its port: open Space through
    another hostname by adding its origin to ``ALLOWED_ORIGINS``.
    """
    addressed = _addressed(request)
    if addressed is None:
        return False
    host, port = addressed
    if _is_address(host) or host.endswith(".localhost"):
        return True
    for origin in request.scope.get(TRUSTED_ORIGINS_KEY, ()):
        parsed = _parse_origin(origin)
        if parsed is not None and parsed[1] == host and (port is None and parsed[2] == _default_port(parsed[0])
                                                          or port == parsed[2]):
            return True
    suffix = coder_host_suffix()
    if suffix is None or port is not None:
        return False
    for ending in (suffix, _short_coder_suffix(suffix)):
        if ending and host.endswith(ending):
            label = host[: -len(ending)]
            return bool(label) and "." not in label and all(c.isalnum() or c == "-" for c in label)
    return False


def key_read_allowed(request: Request, *, behind_coder: bool = False) -> bool:
    """Whether a read of stored key values may be answered. One of these holds:

    - :func:`read_host_allowed` answers for the address;
    - the request carries ``Sec-Fetch-Site``, which a browser adds over https
      and on localhost;
    - ``behind_coder`` (a route another server reads through Coder's proxy):
      this is a Coder workspace, and the address has no port.
    """
    if read_host_allowed(request) or "sec-fetch-site" in request.headers:
        return True
    try:
        port = request.url.port
    except ValueError:
        return False
    return behind_coder and port is None and bool(os.environ.get(CODER_PROXY_ENV))


def is_local_mutation(request: Request) -> bool:
    """A loopback peer whose request, if it came from a browser, passes :func:`origin_allowed`."""
    return is_loopback_peer(request) and origin_allowed(request)
