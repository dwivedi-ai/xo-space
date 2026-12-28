"""This install's settings, and the environment the server gets."""

from __future__ import annotations

import contextlib
import os
import re
import socket
import subprocess
from pathlib import Path
from typing import Any, Mapping

from command.places import Places, Problem, read_json, write_json

DEFAULT_PORT = 5002
PORTS_TRIED = 20

#: What a program needs to reach the network from behind a proxy. A background service doesn't get these
#: from the person's shell, so they are recorded. Keys and tokens are not: those belong in settings/space.env.
NETWORK = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy",
           "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "LANG", "LC_ALL")

#: Folders where command-line tools usually are and a service's PATH usually isn't.
USUAL = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")

_LINE = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)")


def load(places: Places) -> dict[str, Any]:
    return {"host": "127.0.0.1", "port": DEFAULT_PORT, "projects": str(Path.home() / "xo-projects"),
            "path": "", "network": {}, "start_at_login": True, "service": True, **read_json(places.settings)}


def change(places: Places, **new: Any) -> dict[str, Any]:
    """Save ``new`` over what is there. Keys of a newer version stay as they are."""
    write_json(places.settings, {**read_json(places.settings), **new})
    return load(places)


def read_env(path: Path) -> dict[str, str]:
    """A KEY=value file, read the way the server's own python-dotenv reads the plain cases."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    values = {}
    for line in lines:
        if line.lstrip().startswith("#") or not (match := _LINE.match(line)):
            continue
        key, value = match[1], match[2].strip()
        if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
            value = value[1:value.find(value[0], 1)]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
            value = "" if value.startswith("#") else value
        values[key] = value
    return values


# ── PATH ─────────────────────────────────────────────────────────────────────

def join_path(*paths: str) -> str:
    """Every folder of these PATHs once, in order."""
    return os.pathsep.join(dict.fromkeys(part for path in paths for part in path.split(os.pathsep) if part))


def login_path() -> str:
    """PATH as the person's own shell sets it up, or "" when it can't be read."""
    shell = os.environ.get("SHELL") or "/bin/sh"
    if Path(shell).name not in ("bash", "zsh", "sh", "dash", "ksh"):
        show, flags = "string join : $PATH", ["-l", "-c"]           # fish
        if Path(shell).name != "fish":
            return ""
        show = f"echo; echo XO-PATH=({show})"
    else:
        show, flags = 'printf "\\nXO-PATH=%s\\n" "$PATH"', ["-l", "-i", "-c"]
    try:
        # A session of its own: an interactive shell would otherwise take the terminal away from this command.
        found = subprocess.run([shell, *flags, show], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=10, start_new_session=True, errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return ""
    lines = [line[len("XO-PATH="):] for line in found.stdout.splitlines() if line.startswith("XO-PATH=")]
    return lines[-1] if lines else ""


def record_shell(places: Places) -> None:
    """Keep the PATH and proxy settings of the person's shell for the service, which gets neither by itself."""
    path = join_path(login_path(), os.environ.get("PATH", ""), *(os.path.expanduser(p) for p in USUAL))
    network = {**load(places)["network"], **{k: os.environ[k] for k in NETWORK if os.environ.get(k)}}
    change(places, path=path, network=network)


LOCAL_HOSTS = ("", "0.0.0.0", "::", "127.0.0.1", "::1", "localhost")


# ── the server's environment ─────────────────────────────────────────────────

def projects(places: Places) -> str:
    """The projects folder. The one saved in Space's own settings page comes first."""
    saved = read_env(places.state / "settings" / "roots.env").get("XO_PROJECTS_ROOT")
    return os.path.expanduser(saved or load(places)["projects"])


def wanted(places: Places) -> tuple[str, int, bool]:
    """Host, port, and whether someone asked for exactly this port.

    A value in this command's environment comes first (a container), then settings/space.env."""
    kept = load(places)
    file = read_env(places.env_file)
    host = (os.environ.get("HOST") or file.get("HOST") or kept["host"]).strip()
    if os.environ.get("HOST") and not re.fullmatch(r"[0-9.]+|[0-9A-Fa-f:]+|localhost", host):
        host = file.get("HOST") or kept["host"]         # some shells export HOST as the machine's name
    port = (os.environ.get("PORT") or file.get("PORT") or str(kept["port"])).strip()
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise Problem(f"PORT is {port!r}. It has to be a number between 1 and 65535.")
    return host, int(port), int(port) != DEFAULT_PORT


def port_free(host: str, port: int) -> bool:
    if host in LOCAL_HOSTS:
        # A program on the other kind of localhost (IPv4 or IPv6) doesn't stop us from having the port, but the
        # browser may then reach that one.
        for near in ("127.0.0.1", "::1"):
            with contextlib.suppress(OSError), socket.create_connection((near, port), timeout=0.5):
                return False
    try:
        family, kind, proto, _, address = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                                             flags=socket.AI_PASSIVE)[0]
        with socket.socket(family, kind, proto) as trial:
            trial.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            trial.bind(address)
        return True
    except OSError:
        return False


def pick_port(host: str, port: int, exact: bool) -> int:
    """``port``, or the next free one when nobody asked for exactly this port."""
    if port_free(host, port):
        return port
    if exact:
        raise Problem(f"Port {port} is in use by another program. Stop that program, or choose another port "
                      "with PORT=… in settings/space.env.")
    for other in range(port + 1, port + PORTS_TRIED):
        if port_free(host, other):
            return other
    raise Problem(f"Ports {port} to {port + PORTS_TRIED - 1} are all in use.")


def local_url(host: str, port: int) -> str:
    """The address on this machine."""
    if host in LOCAL_HOSTS:
        return f"http://localhost:{port}"
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def _has_ui(places: Places) -> bool:
    return (places.root() / "ui" / "current").is_file()


def missing_ui(places: Places) -> str | None:
    """What to say when this download came without the web pages and nobody named a build of them."""
    named = os.environ.get("XO_UI_DIR") or read_env(places.env_file).get("XO_UI_DIR")
    if named or _has_ui(places):
        return None
    return ("This download has no web pages in it, so your browser shows only a note. To add them, build xo-coworker, "
            f"put XO_UI_DIR=/full/path/to/xo-coworker in {places.env_file}, then run: xo-space restart")


def server_env(places: Places, version: str | None, host: str, port: int,
               outer: Mapping[str, str] | None = None) -> dict[str, str]:
    kept = load(places)
    env = dict(os.environ if outer is None else outer)
    path = join_path(kept["path"], env.get("PATH", ""), *(os.path.expanduser(p) for p in USUAL))
    folder = projects(places) if "XO_PROJECTS_ROOT" not in env else env["XO_PROJECTS_ROOT"]
    # The person's own choices: this environment, then their file, then the defaults of a local install.
    for source in (read_env(places.env_file), kept["network"], {
        "STAGE": "local",
        "QUIRQ_SKIP_BOOT_INSTALL": "1",                 # starting never installs anything
        "QUIRQ_WATCHER_SOURCE_MODE": "all",
        "QUIRQ_RUNTIME_FILE": str(places.state / "settings" / "runtime.env"),
        "QUIRQ_SECRETS_FILE": str(places.state / "secrets" / "secrets.env"),
        "QUIRQ_PUBLIC_URL": local_url(host, port),
        "AI_WORKSPACE_ROOT": folder,
        **({"XO_UI_DIR": str(places.root() / "ui")} if _has_ui(places) else {}),
    }):
        for key, value in source.items():
            if not env.get(key, "").strip():
                env[key] = value
    # What only this command knows.
    env.update({
        "PATH": path, "HOST": host, "PORT": str(port), "QUIRQ_STATE_ROOT": str(places.state),
        "XO_PROJECTS_ROOT": folder, "UVICORN_RELOAD": "false",
        "QUIRQ_MANAGED_CONTAINER": "true",              # "a supervisor starts me again when I end"
        "XO_SPACE_SUPERVISED": "1", "XO_SPACE_VERSION": version or "", "XO_SPACE_ENV_FILE": str(places.env_file),
    })
    return env
