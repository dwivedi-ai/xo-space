"""Settings: loads the environment, then reads what the server itself is configured with.

Importing this module loads the environment, once, so it comes before every
module that reads a variable at import (``app/main.py`` imports it first).
Highest first: a variable the shell exports with a value, ``roots.env`` (the
storage roots only), the checkout's ``.env``. ``runtime.env`` and the secrets
file, which the Setup tab writes, are read last and replace what is there.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

from app.core.paths import ENV_FILE, quirq_state_dir, secrets_dir, settings_dir


def _prune_blank_env_shadows(dotenv_path: Path) -> None:
    """Drop variables exported blank that the checkout's ``.env`` can fill.

    A var exported *empty* (a launcher that always exports ``XO_SPACE_ID``,
    say, whether or not it has one) is still present in ``os.environ``, and
    python-dotenv skips a key on membership, not truthiness. Plain
    ``load_dotenv()`` would therefore leave the blank in place and the ``.env``
    value would never land: exporting empty ends up worse than not exporting
    at all. The symptom is a configured value reading as unset (sharing parks
    on an empty ``XO_SPACE_ID`` despite ``.env`` naming the workspace).

    Only keys ``.env`` has a non-empty value for are dropped, so a variable
    that legitimately uses ``""`` as an off switch keeps its blank, and a
    non-empty export still outranks the file. Runs before ``_shell_env_keys``
    is snapshotted so roots.env precedence stays consistent with it.
    """
    try:
        values = dotenv_values(dotenv_path)
    except OSError:
        return
    for key, value in (values or {}).items():
        if (value or "").strip() and not os.environ.get(key, "").strip():
            os.environ.pop(key, None)


# Keys already exported by the shell are recorded first: they outrank every
# file below, exactly as install.sh orders them, but only when they actually
# carry a value, which is what the prune guarantees.
_prune_blank_env_shadows(ENV_FILE)
_shell_env_keys = frozenset(os.environ)
load_dotenv()


def _load_storage_roots() -> None:
    """Apply ``<state root>/roots.env``: the storage roots the Setup tab writes.

    Precedence, mirroring install.sh: shell env > roots.env >
    the checkout's .env. Loading it here is what makes the Setup tab's XO
    root real for every reader (all of which resolve through
    ``paths.xo_projects_root()``) after a restart, instead of only
    when the installer is re-run.

    The file is anchored to the state root we can see right now; if it
    relocates the state root, runtime.env and secrets are then read from the
    new location.
    """
    anchor = Path(
        (os.getenv("QUIRQ_STATE_ROOT", "") or "").strip() or Path.home() / ".quirq"
    ).expanduser()
    # settings/roots.env since the state root has folders; roots.env before.
    roots_file = anchor / settings_dir().name / "roots.env"
    if not roots_file.is_file():
        roots_file = anchor / "roots.env"
    try:
        values = dotenv_values(roots_file)
    except OSError:
        return
    for key in ("XO_PROJECTS_ROOT", "QUIRQ_STATE_ROOT"):
        value = (values.get(key) or "").strip()
        if value and key not in _shell_env_keys:
            os.environ[key] = value


def _settings_file(configured: str, new: Path, old: Path) -> str:
    """The file to load: the configured path, else its new home. When that is
    the new home and it does not exist yet, the file from before the state
    root had folders is read instead: the move into settings/ and secrets/
    happens at start (services/storage/layout.py), after this load."""
    path = Path(configured).expanduser() if configured else new
    if path == new and not path.is_file() and old.is_file():
        return str(old)
    return str(path)


def _load_settings_files() -> None:
    """``runtime.env``, then the secrets file when one is configured: both replace what is set."""
    root = quirq_state_dir()
    runtime = (os.getenv("QUIRQ_RUNTIME_FILE", "") or "").strip()
    load_dotenv(_settings_file(runtime, settings_dir() / "runtime.env", root / "runtime.env"), override=True)
    secrets = (os.getenv("QUIRQ_SECRETS_FILE", "") or "").strip()
    if secrets:
        load_dotenv(_settings_file(secrets, secrets_dir() / "secrets.env", root / "secrets.env"), override=True)


_load_storage_roots()
_load_settings_files()

STAGE = (os.getenv("STAGE", "beta") or "beta").strip().lower()
IS_LOCAL_STAGE = STAGE == "local"

#: The other sites a browser may call this API from.
CORS_ORIGINS = [
    o.strip()
    for o in os.getenv("ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000").split(",")
    if o.strip()
]


def reload_on_change() -> bool:
    return os.getenv("UVICORN_RELOAD", "").strip().lower() in ("1", "true", "yes")
