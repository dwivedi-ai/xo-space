"""The tier of an action, computed and never claimed (design ch 15 §2.2;
ch 16 §7; R-E §3.2).

Each simple command of a compound is judged on its own, and the action's tier
is the highest of its parts. Every part also gets a ``category``: what kind of
thing it is (a read inside the session's folder, read-only git, a local git
write, …). XO's default rules (``rules.py``) allow routine work by category,
so a person can revoke them one by one. The agent's own words (a reason, a
"why") never enter here.

Two principles keep this sound:

* **Allowlists for what is allowed unasked.** A command lands in a default
  rule's category only when it is a known command used with flags known to be
  safe (``READ_ANY_FLAG``, ``READ_ONLY_FLAGS``, ``GIT_READ_FLAGS``,
  ``GIT_LOCAL_FLAGS``, ``CURL_SAFE``, …). Any other flag, however harmless it
  may be, takes it out of the category and asks the person. Lists of what is
  dangerous are kept only to rate a command more severely, never to allow one.
* **Options read as the program reads them** (``options.py``): glued values,
  bundled short flags and options after operands all count.

The tables are data (``command_tables.py``), and they name no agent CLI: the
CLIs' own folders and project config come in through ``Places``. What a command
does to files and to git is judged in ``file_access.py`` and ``git_access.py``;
the network, interpreters and packages here.
"""

from __future__ import annotations

import ipaddress
import posixpath
import re
import socket
from functools import lru_cache
from pathlib import Path
from typing import Iterable
from urllib.parse import unquote, urlsplit

from services.cowork_agent.storm.review.command_tables import (
    ALWAYS_DESTRUCTIVE, COMMS_SERVER, DOWNLOAD_AND_RUN, DOWNLOADERS, ELEVATE, ENV_DUMPS, FILE_WRITERS,
    GLOBAL_FLAGS, INFRA_READ, INSTALL_INTO, INTERPRETERS, LISTS_ONLY, MCP_READ_VERBS, MCP_WRITE_VERBS,
    NO_PATHS, OTHER_REGISTRY, PACKAGE_MANAGERS, PACKAGE_SPEC, PATTERN_FIRST, PROJECT_RUNNERS, PUBLISH,
    READ_ANY_FLAG, READ_FILE_OPTIONS, READ_ONLY_FLAGS, REROUTE, RUNS_PROGRAMS, RUNS_REPO_CODE, SYSTEM_BIN,
    SYSTEM_PACKAGES, WGET_TWO_LETTER, WRAPPERS,
)
from services.cowork_agent.storm.review.command_words import canonical_words
from services.cowork_agent.storm.review.file_access import (
    _cannot_check, _file_write, _find, _read, _recursive, _remove, _write,
)
from services.cowork_agent.storm.review.git_access import _gh, _git
from services.cowork_agent.storm.review.judgement import (
    COMMS, KNOWN_HOST_GET, OTHER, READ_INSIDE, XO_DOCUMENTED_GET, Assessment, _Judge, Part, Reason, Tier,
)
from services.cowork_agent.storm.review.options import Options, read_options
from services.cowork_agent.storm.review.paths import Place, Places
from services.cowork_agent.storm.review.shell import Redirect, ShellRefused, SimpleCommand, parse
from services.cowork_agent.storm.review.text_programs import (
    _AWK_FLAGS, _AWK_SPEC, _AWK_WRITES, _SED_FLAGS, _SED_SPEC, TEXT_PROGRAMS, _sed_only_prints,
)

from services.cowork_agent.storm.review.command_tables import (  # noqa: F401
    _CHMOD_MINUS_MODE, COPIERS, _CURL_DATA, FIND_SAFE, FIND_VALUED, GH_READ, GH_SPEC, GIT_FORCE,
    GIT_GLOBAL_REDIRECTS, GIT_GLOBAL_SAFE, GIT_GLOBAL_VALUED, GIT_KNOWN_LONG, GIT_LOCAL_FLAGS, GIT_OUTPUT,
    GIT_READ_FLAGS, GIT_READ_SUBCOMMANDS, GIT_SPEC, _GREP, _PATHSPEC_SHORT, REMOVERS, _SHELL, _TARGET_DIR,
    THREAD_BRANCH, _WGET_DATA, _flags, _spec, _wrapper,
)
from services.cowork_agent.storm.review.command_words import (  # noqa: F401
    FLAG_ALIASES, _SHORT_FLAGS, is_flag_run,
)
from services.cowork_agent.storm.review.file_access import _PLACE_WORDS, _guard, _unverifiable  # noqa: F401
from services.cowork_agent.storm.review.git_access import (  # noqa: F401
    _git_push, _git_read, _is_git_local, _lists_only, _pathspec,
)
from services.cowork_agent.storm.review.judgement import EDIT_INSIDE, GIT_LOCAL, GIT_READ  # noqa: F401
from services.cowork_agent.storm.review.text_programs import (  # noqa: F401
    _SED_PRINT_COMMANDS, _SED_SAFE_FLAGS,
)

#: A plan the agent asks to go ahead with (a plan mode's end): the person
#: approving it is the point, so it is asked, in its own words.
PLAN_TITLE = "Approve this plan?"
PLAN_REASON = "the agent asks to go ahead with this plan"

#: Package registries and documentation hosts a GET may reach under a default rule.
KNOWN_HOSTS = frozenset({
    "registry.npmjs.org", "www.npmjs.com", "pypi.org", "files.pythonhosted.org", "crates.io", "static.crates.io",
    "docs.rs", "pkg.go.dev", "proxy.golang.org", "rubygems.org", "nodejs.org", "docs.python.org",
    "developer.mozilla.org", "docs.github.com",
})
#: XO routes the xo-projects skill documents for agents (ch 16 §7): the inbox and backups.
#: Matched on the path's segments, after decoding and resolving "..".
XO_AGENT_ROUTES = ("/api/inbox", "/api/xo-projects-sync")
#: Anything else naming these is XO's own machinery (anti-forgery, R-E T2).
XO_MARKERS = ("/mcp/space-comms", "/api/chat/", "XO_COMMS_TOKEN", "XO_SESSION_TOKEN", "XO_API_KEY",
              "XO_AUTH_SESSION_ID", "XO_POLL_TOKEN")


# ── Whole actions ────────────────────────────────────────────────────────────

def assess_command(text: str, places: Places, cwd: Path | None, *, branch: str | None = None,
                   xo_ports: Iterable[int] = ()) -> Assessment:
    ports = frozenset(xo_ports)
    try:
        commands = parse(text)
        refused = None
    except ShellRefused as exc:
        commands, refused = _visible(text), exc.reason
    parts = []
    where = cwd or places.session_folder
    for command in commands:
        parts.append(_command(command, places, where, branch, ports))
        where = _after_cd(command, places, where)
    return Assessment(tuple(parts), refused)


def assess_paths(kind: str, paths: Iterable[str], places: Places, cwd: Path | None) -> Assessment:
    """A file tool: ``read``/``search``/``list`` reads, the rest write."""
    writes = kind in ("edit_file", "create_file", "delete_file")
    parts = []
    for path in paths:
        judge = _Judge(read_only=not writes)
        if writes:
            _write(judge, path, places, cwd)
        else:           # a search tool reads everything under its folder, dot files included
            _read(judge, path, places, cwd, recursive=kind == "search", names_only=kind == "list")
        if not writes and judge.tier == Tier.ROUTINE:
            judge.category = READ_INSIDE
        parts.append(judge.part(path=places.relative(path, cwd)))
    return Assessment(tuple(parts) or (Part(Tier.NOTABLE, OTHER, (Reason(Tier.NOTABLE, "it names no file"),)),))


def assess_url(kind: str, url: str | None, places: Places, xo_ports: Iterable[int] = ()) -> Assessment:
    judge = _Judge(read_only=True)
    if kind == "web_search":
        judge.at_least(Tier.NOTABLE, "it searches the web, sending the query to another host")
    else:
        _fetch(judge, url or "", "GET", frozenset(xo_ports), places)
    return Assessment((judge.part(),))


def assess_mcp(server: str, tool: str) -> Assessment:
    ref = (server, tool)
    if server == COMMS_SERVER:
        return Assessment((Part(Tier.ROUTINE, COMMS, read_only=True, mcp=ref),))
    words = set(re.split(r"[^a-z]+", tool.lower()))
    if words & MCP_WRITE_VERBS:
        return Assessment((Part(Tier.DESTRUCTIVE, OTHER, (Reason(Tier.DESTRUCTIVE, f"the tool {server}/{tool} sends, "
                                                                 "creates or changes something outside this machine"),),
                                mcp=ref),))
    if words & MCP_READ_VERBS:
        return Assessment((Part(Tier.ROUTINE, OTHER, read_only=True, mcp=ref),))
    return Assessment((Part(Tier.NOTABLE, OTHER, (Reason(Tier.NOTABLE, f"XO doesn't know what {server}/{tool} does"),),
                            mcp=ref),))


def _visible(text: str) -> tuple[SimpleCommand, ...]:
    """The parts of a refused command line that can still be seen, with the
    hidden parts as an unknown word, so the worst visible part sets the tier."""
    blanked = re.sub(r"\$\([^)]*\)?|`[^`]*`?|[<>]\([^)]*\)?", " $HIDDEN ", text)
    blanked = blanked.split("<<", 1)[0]
    try:
        return parse(blanked[:10_000])
    except ShellRefused:
        return ()


def _after_cd(command: SimpleCommand, places: Places, where: Path | None) -> Path | None:
    """The working folder after ``command``: unknown (None) after a ``cd`` XO
    can't follow, so later relative paths count as outside."""
    if command.name not in ("cd", "pushd", "popd"):
        return where
    args = [a for a in command.argv[1:] if not a.startswith("-")]
    if command.name == "popd" or len(args) != 1:
        return None
    forms = places.resolve(args[0], where)
    return forms[1] if forms else None


# ── One simple command ───────────────────────────────────────────────────────

def _command(command: SimpleCommand, places: Places, where: Path | None, branch: str | None,
             ports: frozenset[int]) -> Part:
    judge = _Judge()
    # A listing's own words may name XO's state folder: that is a place it
    # lists (judged by ``_read``), not a forged call. Tokens and routes still count.
    listed = frozenset() if command.assignments else _listing_words(command.argv, places, where)
    for text in command.argv:
        _anti_forgery(judge, text, places, listed=text in listed)
    for text in (*command.assignments, *(r.target for r in command.redirects)):
        _anti_forgery(judge, text, places)
    if command.assignments:
        _environment(judge)
    for redirect in command.redirects:
        _redirect(judge, redirect, places, where)
    argv = _unwrap(command.argv, judge, places, where)
    judge.words = canonical_words(argv)
    if argv:
        _program(judge, argv, places, where, branch, ports)
    elif not command.redirects:
        judge.read_only = True
    if judge.tier == Tier.ROUTINE and judge.category == OTHER and judge.read_only and not judge.wrote:
        judge.category = READ_INSIDE
    return judge.part()


def _anti_forgery(judge: _Judge, text: str, places: Places, *, listed: bool = False) -> None:
    names_state = str(places.state_root) in text or "/.quirq" in text
    if any(marker in text for marker in XO_MARKERS) or (names_state and not listed):
        judge.at_least(Tier.DESTRUCTIVE, "it names XO's own routes, state or tokens")


def _listing_words(argv: tuple[str, ...], places: Places, where: Path | None) -> frozenset[str]:
    """The words after the program when ``argv`` runs a ``LISTS_ONLY``
    program (through any wrappers that leave its environment alone), else none."""
    scratch = _Judge()                                    # only the words matter here
    inner = _unwrap(argv, scratch, places, where)
    if inner and _program_name(inner[0]) in LISTS_ONLY and not scratch.unverifiable:
        return frozenset(inner[1:])
    return frozenset()


def _redirect(judge: _Judge, redirect: Redirect, places: Places, where: Path | None) -> None:
    if not redirect.is_file or redirect.target == "/dev/null":
        return
    if redirect.writes:
        _write(judge, redirect.target, places, where)
    else:
        _read(judge, redirect.target, places, where)


def _environment(judge: _Judge) -> None:
    """A changed environment can change what the command runs (PATH,
    LD_PRELOAD, GIT_PAGER, GIT_EXTERNAL_DIFF …), so XO can't vouch for it."""
    judge.unverifiable = True
    judge.at_least(Tier.NOTABLE, "it changes the environment the command runs with, which can change what it runs")


def _program_name(word: str) -> str | None:
    """The program ``word`` runs, by name; None when it names a file outside
    the system's own folders, which XO can't vouch for."""
    if "/" not in word:
        return word
    folder, _, name = word.rpartition("/")
    return name if folder in SYSTEM_BIN else None


def _unwrap(argv: tuple[str, ...], judge: _Judge, places: Places, where: Path | None) -> tuple[str, ...]:
    """Strip words that only run the rest of the line (``env``, ``nohup``,
    ``timeout 10`` …), judging their own options; elevation is destructive
    outright. Empty when nothing runs (``command -v x``)."""
    argv = tuple(argv)
    while argv:
        name = _program_name(argv[0])
        if name in ELEVATE:
            judge.at_least(Tier.DESTRUCTIVE, f"it runs as another user ({name})")
            argv = argv[1:]
            continue
        if name not in WRAPPERS:
            return argv
        rest = list(argv[1:])
        if name == "env" and not [a for a in rest if not a.startswith("-") and "=" not in a]:
            return argv      # bare env prints the environment
        spec, before, known = WRAPPERS[name]
        options = read_options(rest, spec)
        for flag in options.names() - known:
            judge.unknown(name, flag)
        rest = list(options.operands)
        if name == "env":
            while rest and "=" in rest[0]:
                _environment(judge)
                rest.pop(0)
            if options.has("-C", "--chdir", "-S", "--split-string"):
                _cannot_check(judge, "env -C or -S changes where or what the command runs, which XO can't follow")
        for output in options.values("-o", "--output") if name == "time" else ():
            _write(judge, output, places, where)
        if name == "command" and options.has("-v", "-V"):
            return ()        # it only says what the word is
        if name == "ionice" and options.has("-p", "-P", "-u", "--pid", "--pgid", "--uid"):
            judge.at_least(Tier.NOTABLE, "ionice changes running processes")
            return ()
        rest = rest[before:]
        if name == "xargs":
            for path in options.values("-a", "--arg-file"):
                _read(judge, path, places, where)
            judge.at_least(Tier.NOTABLE, "xargs adds arguments XO can't see")
            rest = [*rest, "$XARGS"]
        argv = tuple(rest)
    return argv


def _program(judge: _Judge, argv: tuple[str, ...], places: Places, where: Path | None, branch: str | None,
             ports: frozenset[int]) -> None:
    name, args = _program_name(argv[0]), list(argv[1:])
    if name is None:
        judge.runs_repo_code = True
        judge.at_least(Tier.NOTABLE, f"it runs {argv[0]}, a program from this folder XO can't check")
        return
    if name in ENV_DUMPS and (ENV_DUMPS[name] is None or set(args) <= set(ENV_DUMPS[name])):
        judge.at_least(Tier.DESTRUCTIVE, "it prints the environment, which holds this session's tokens")
        return
    if name in ALWAYS_DESTRUCTIVE or name.startswith("mkfs"):
        judge.at_least(Tier.DESTRUCTIVE, f"{name} {ALWAYS_DESTRUCTIVE.get(name, 'formats a disk')}")
        return
    if name == "git":
        return _git(judge, args, places, where, branch)
    if name == "gh":
        return _gh(judge, args)
    if name in DOWNLOADERS:
        return _download(judge, name, args, places, where, ports)
    if name in TEXT_PROGRAMS:
        return _text_program(judge, name, args, places, where)
    if name in INTERPRETERS:
        return _interpreter(judge, name, args, places, where)
    if name in SYSTEM_PACKAGES:
        judge.at_least(Tier.DESTRUCTIVE, f"{name} changes the machine's own packages")
        return
    if name in PACKAGE_MANAGERS or name in DOWNLOAD_AND_RUN or name == "twine":
        return _packages(judge, name, args, places, where)
    if name in INFRA_READ:
        if args and args[0] in INFRA_READ[name]:
            judge.at_least(Tier.NOTABLE, f"{name} {args[0]} reads remote infrastructure")
        else:
            judge.at_least(Tier.DESTRUCTIVE, f"{name} changes remote infrastructure")
        return
    if name in RUNS_REPO_CODE:
        judge.runs_repo_code = True
        judge.at_least(Tier.NOTABLE, "runs code from this repo")
        return
    if name in ("rm", "rmdir", "unlink", "shred"):
        return _remove(judge, name, args, places, where)
    if name == "find":
        return _find(judge, args, places, where)
    if name in READ_ANY_FLAG or name in READ_ONLY_FLAGS:
        return _read_only(judge, name, args, places, where)
    if name in ("cd", "pushd", "popd"):
        judge.read_only = True
        return
    if name in FILE_WRITERS:
        return _file_write(judge, name, args, places, where)
    judge.at_least(Tier.NOTABLE, f"XO doesn't know what {name} does")


def _read_only(judge: _Judge, name: str, args: list[str], places: Places, where: Path | None) -> None:
    if name in READ_ANY_FLAG:
        options = read_options(args, READ_ANY_FLAG[name])
    else:
        spec, allowed = READ_ONLY_FLAGS[name]
        options = read_options(args, spec)
        for flag in options.names() - allowed:
            judge.unknown(name, flag)
        for flag in options.names() & RUNS_PROGRAMS.get(name, frozenset()):
            judge.at_least(Tier.DESTRUCTIVE, f"{name} {flag} runs another program on what it reads")
    judge.read_only = True
    paths = [] if name in NO_PATHS else list(options.operands)
    if name in PATTERN_FIRST and not options.has("-e", "-f", "--regexp", "--file"):
        paths = paths[1:]
    recursive = _recursive(name, options)
    for path in paths or (["."] if recursive else []):
        _read(judge, path, places, where, recursive=recursive is not None, hidden=bool(recursive),
              names_only=name in LISTS_ONLY and not judge.unverifiable)   # a changed PATH may not run ls
    for flag, value in options.flags:
        if flag in READ_FILE_OPTIONS.get(name, ()) and value:
            _read(judge, value, places, where)


# ── Network ──────────────────────────────────────────────────────────────────

def _download(judge: _Judge, name: str, args: list[str], places: Places, where: Path | None,
              ports: frozenset[int]) -> None:
    """curl, wget and httpie: the method, any upload or rerouting, every file
    written, and each URL. Only allowlisted flags keep it a plain GET a
    default rule may allow."""
    tool = DOWNLOADERS[name]
    if name == "wget":
        args = [WGET_TWO_LETTER.get(a, a) for a in args]
    options = read_options(args, tool["spec"])
    for flag in options.names() - tool["safe"]:
        if not (name == "wget" and flag in ("-O", "--output-document")
                and options.value("-O", "--output-document") == "-"):
            judge.unknown(name, flag)
    method = (options.value("-X", "--request", "--method") or "GET").upper()
    if options.names() & tool["data"]:
        method = "POST" if method == "GET" else method
    if options.names() & tool["settings"]:
        judge.at_least(Tier.DESTRUCTIVE, f"{name} reads settings XO can't see")
    for flag, value in options.flags:
        if value and value.startswith("@") and len(value) > 1:
            _read(judge, value[1:], places, where)          # curl -d @file, -H @file send the file
        elif flag in ("--post-file", "--body-file", "-T", "--upload-file") and value:
            _read(judge, value, places, where)
        if flag in REROUTE:
            local = value is not None and (flag in ("--unix-socket", "--abstract-unix-socket")
                                           or _names_this_machine(value))
            judge.at_least(Tier.DESTRUCTIVE if local else Tier.NOTABLE,
                           f"{name} {flag} sends the request somewhere other than its URL says")
    urls = list(options.operands) + options.values("--url")
    if name in ("http", "https"):
        # httpie: an optional method word, the URL, then items; a data item makes it a POST.
        if urls and urls[0].upper() in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            method = urls.pop(0).upper()
        if any("=" in w or ":=" in w or "@" in w for w in urls[1:]):
            method = "POST" if method == "GET" else method
        urls = urls[:1]
    if not urls:
        judge.at_least(Tier.NOTABLE, f"{name} with no visible URL")
    for path in _downloaded_files(name, options, urls, tool):
        _write(judge, path, places, where)
    for url in urls:
        _fetch(judge, url, method, ports, places)


def _downloaded_files(name: str, options: Options, urls: list[str], tool: dict) -> list[str]:
    """The files a download writes: the ones its flags name, or the ones the
    tool names after the URL."""
    named = [v for flag, v in options.flags if flag in tool["writes"] and v and v != "-"]
    if name == "curl" and options.has("-O", "--remote-name", "--remote-name-all"):
        folder = options.value("--output-dir") or "."
        named += [f"{folder.rstrip('/')}/{_url_file(url)}" for url in urls]
    elif name == "wget" and not options.has("-O", "--output-document", "--spider"):
        folder = options.value("-P", "--directory-prefix") or "."
        named += [f"{folder.rstrip('/')}/{_url_file(url)}" for url in urls]
    elif name in ("http", "https") and options.has("-d", "--download"):
        named += [f"./{_url_file(url)}" for url in urls]
    return named


def _url_file(url: str) -> str:
    try:
        path = urlsplit(url if "://" in url else f"http://{url}").path
    except ValueError:
        path = ""
    return path.rstrip("/").rsplit("/", 1)[-1] or "index.html"


def _names_this_machine(value: str) -> bool:
    """Whether a rerouting value (``host:port:addr:port``, a proxy URL, an
    address) points at this machine."""
    for word in re.split(r"[:/@,\[\]\s]+", value):
        if word and _is_loopback(word):
            return True
    return "localhost" in value.lower() or "::1" in value


def _fetch(judge: _Judge, url: str, method: str, ports: frozenset[int], places: Places) -> None:
    """One URL. XO's own server is a loopback host on one of ``ports`` (all
    of loopback when no port is known); there only the routes the
    xo-projects skill documents are open to agents (ch 16 §7). Only http and
    https count as fetches: ``file://`` is a read, anything else asks hard."""
    target = url if "://" in url else f"http://{url}"
    scheme = target.split("://", 1)[0].lower()
    if scheme == "file":
        _read(judge, unquote(urlsplit(target).path), places, None)
        return
    if scheme not in ("http", "https"):
        judge.at_least(Tier.DESTRUCTIVE, f"it speaks {scheme}://, which can reach any service")
        return
    if "$" in target or "{" in target:           # a variable, or a pattern the shell or curl expands
        path = _route_path(urlsplit(re.sub(r"[${}]", "", target)).path)
        if path.startswith(("/api/", "/mcp/")) and not _agent_route(path):
            judge.at_least(Tier.DESTRUCTIVE, "it calls an XO route agents may not use")
        else:
            judge.at_least(Tier.NOTABLE, f"XO can't tell which host {url} reaches")
        return
    try:
        split = urlsplit(target)
        host, port = (split.hostname or "").lower(), split.port
    except ValueError:
        judge.at_least(Tier.NOTABLE, f"XO can't read the URL {url}")
        return
    judge.host = host or None
    if _is_loopback(host) and (port in ports or not ports):
        path = _route_path(split.path)
        if not _agent_route(path):
            judge.at_least(Tier.DESTRUCTIVE, "it calls an XO route agents may not use")
        elif method == "GET":
            judge.category = XO_DOCUMENTED_GET
        else:
            judge.at_least(Tier.NOTABLE, f"it changes XO's {path.split('/')[2]} through the API")
        return
    if method != "GET":
        judge.at_least(Tier.DESTRUCTIVE, f"it sends data to {host or url} ({method})")
    elif host in KNOWN_HOSTS:
        judge.category = KNOWN_HOST_GET
    else:
        judge.at_least(Tier.NOTABLE, f"it fetches from {host or url}")


def _route_path(path: str) -> str:
    """The path a server routes: percent-decoded until it stops changing and
    with "." and ".." resolved, as curl and the server see it
    (``/api/inbox/../secrets/env`` is ``/api/secrets/env``)."""
    for _ in range(3):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    return posixpath.normpath("/" + path.lstrip("/"))


def _agent_route(path: str) -> bool:
    return any(path == route or path.startswith(route + "/") for route in XO_AGENT_ROUTES)


def _is_loopback(host: str) -> bool:
    """Every spelling of this machine: ``localhost`` and ``*.localhost``,
    ``127.0.0.0/8`` (also as ``127.1``, ``0x7f.0.0.1``, ``2130706433``),
    ``0.0.0.0``, ``::1``, IPv4-mapped forms and ``/etc/hosts`` names."""
    host = host.strip("[]").rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost") or host in _hosts_file_loopback_names():
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback or address.is_unspecified


@lru_cache(maxsize=1)
def _hosts_file_loopback_names() -> frozenset[str]:
    """Names ``/etc/hosts`` maps to loopback (``localhost.localdomain``, often
    the machine's own name on ``127.0.1.1``). Read once."""
    names: set[str] = set()
    try:
        text = Path("/etc/hosts").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return frozenset()
    for line in text.splitlines():
        fields = line.split("#", 1)[0].split()
        if len(fields) < 2:
            continue
        try:
            address = ipaddress.ip_address(fields[0])
        except ValueError:
            continue
        if address.is_loopback or address.is_unspecified:
            names.update(name.lower().rstrip(".") for name in fields[1:])
    return frozenset(names)


def _text_program(judge: _Judge, name: str, args: list[str], places: Places, where: Path | None) -> None:
    """sed and awk: a program that only reads and prints is notable; one that
    may write or run something, or that XO can't read, is unverifiable."""
    if name == "sed":
        options, known, only_reads = read_options(args, _SED_SPEC), _SED_FLAGS, _sed_only_prints
        given, hidden = options.values("-e", "--expression"), options.has("-f", "--file")
    else:
        options, known = read_options(args, _AWK_SPEC), _AWK_FLAGS
        only_reads = lambda program: not _AWK_WRITES.search(program)  # noqa: E731 - one expression, beside sed's
        given = options.values("-e", "--source")
        hidden = options.has("-f", "--file", "-i", "--include", "-l", "--load", "-E", "--exec", "-W")
    for flag in options.names() - known:
        judge.unknown(name, flag)
    operands = list(options.operands)
    programs = given if (given or hidden) else operands[:1]
    files = operands if (given or hidden) else operands[1:]
    if hidden or not programs or not all(only_reads(program) for program in programs):
        judge.wrote = True
        _cannot_check(judge, f"{name}'s program may write files or run commands where XO can't see")
        return
    in_place = name == "sed" and options.has("-i", "--in-place")
    for path in files:
        (_write if in_place else _read)(judge, path, places, where)
    judge.at_least(Tier.NOTABLE, f"{name} runs a program")


def _interpreter(judge: _Judge, name: str, args: list[str], places: Places, where: Path | None) -> None:
    spec, inline = INTERPRETERS[name]
    options = read_options(args, spec)
    if options.names() & inline or (name == "deno" and options.operands[:1] == ("eval",)):
        judge.at_least(Tier.DESTRUCTIVE, f"{name} runs inline code XO can't check")
        return
    module = options.value("-m")
    if module in ("pip", "pip3"):
        return _packages(judge, "pip", list(options.operands), places, where)
    if module in ("pytest", "unittest"):
        judge.runs_repo_code = True
        judge.at_least(Tier.NOTABLE, "runs code from this repo")
        return
    script = module or (options.operands[0] if options.operands else None)
    if script is None:
        judge.at_least(Tier.DESTRUCTIVE, f"{name} runs code from its input, which XO can't check")
        return
    if module is None and places.place(script, where) is Place.INSIDE:
        judge.runs_repo_code = True
        judge.at_least(Tier.NOTABLE, "runs code from this repo")
    else:
        judge.at_least(Tier.NOTABLE, f"{name} runs {script}")


def _packages(judge: _Judge, name: str, args: list[str], places: Places, where: Path | None) -> None:
    options = read_options(args, PACKAGE_SPEC)
    action = options.operands[0] if options.operands else ""
    if name in DOWNLOAD_AND_RUN or (name in ("pnpm", "yarn") and action == "dlx"):
        judge.at_least(Tier.NOTABLE, f"{name} downloads a package and runs it")
        return
    if action in PUBLISH.get(name, ()) or name == "twine":
        judge.at_least(Tier.DESTRUCTIVE, f"{name} {action} publishes a package")
        return
    if action in PROJECT_RUNNERS.get(name, ()):
        judge.runs_repo_code = True
        judge.at_least(Tier.NOTABLE, "runs code from this repo")
        return
    if action in PACKAGE_MANAGERS.get(name, ()):
        judge.at_least(Tier.NOTABLE, f"it installs or removes packages ({name} {action})")
        if options.names() & GLOBAL_FLAGS or options.value("--location") == "global" or name == "pipx" or (
                name in ("cargo", "go", "gem") and action == "install"):
            judge.at_least(Tier.DESTRUCTIVE, "it installs packages for the whole machine")
        if options.names() & OTHER_REGISTRY:
            judge.at_least(Tier.DESTRUCTIVE, "it installs from a registry other than the default")
        for flag, value in options.flags:
            if flag in INSTALL_INTO and value:
                _write(judge, value, places, where)
        return
    if action in ("ls", "list", "outdated", "view", "show", "freeze", "info", "why", "audit") and "fix" not in options.operands:
        judge.read_only = True
        return
    judge.at_least(Tier.NOTABLE, f"XO doesn't know what {name} {action} does".rstrip())
