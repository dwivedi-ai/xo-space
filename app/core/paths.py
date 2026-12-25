"""Where the program's files are, and where the user's files are.

The one module that knows how deep a file sits in the checkout. Every other
module takes the folder it needs from here, so a folder can move by changing one
line. It imports nothing of the program: ``utils/``, ``services/`` and scripts
that run as a file all read it.

Paths into the checkout are constants. The user's folders follow environment
variables that can change while the program runs (and do in every test), so
those are functions.
"""

from __future__ import annotations

import os
from pathlib import Path

# ── The program's files ───────────────────────────────────────────────────────

REPO_ROOT = Path(__file__).resolve().parents[2]

ENV_FILE = REPO_ROOT / ".env"

#: One folder per agent: ``manifest.json``, ``settings.json``, its scripts and prices.
AGENTS_DIR = REPO_ROOT / "config" / "agents"
SKILLS_CATALOG = REPO_ROOT / "config" / "skills" / "catalog.json"
#: The skills this checkout installs into every agent.
BUNDLED_SKILLS_DIR = REPO_ROOT / ".agents" / "skills"
SPACE_UI_DIR = REPO_ROOT / "space_ui"
#: JSON schemas of the ``.xo/`` documents.
SCHEMA_DIR = REPO_ROOT / "services" / "cowork_agent" / "visualizer" / "schema"
#: What a new project starts with.
PROJECT_TEMPLATE_DIR = REPO_ROOT / "services" / "cowork_agent" / "project_template"

#: Scripts people and supervisors start by these paths.
INSTALL_SCRIPT = REPO_ROOT / "install.sh"
PROCESS_SCRIPT = REPO_ROOT / "cowork-api.sh"
UPDATE_SCRIPT = REPO_ROOT / "cowork-update.sh"

#: Where earlier releases kept user data inside the checkout; only ever read to
#: move what is still there. These name the old places, so they never follow a
#: folder that moves.
LEGACY_DATA_DIR = REPO_ROOT / "data"
LEGACY_SERVICES_DIR = REPO_ROOT / "services"


def agent_dir(name: str) -> Path:
    """``config/agents/<name>/``."""
    return AGENTS_DIR / name


# ── The user's files ──────────────────────────────────────────────────────────

ENV_STATE_ROOT = "QUIRQ_STATE_ROOT"
ENV_PROJECTS_ROOT = "XO_PROJECTS_ROOT"


def quirq_state_dir() -> Path:
    """The machine-local state root: ``~/.quirq/`` or ``$QUIRQ_STATE_ROOT``."""
    configured = (os.getenv(ENV_STATE_ROOT, "") or "").strip()
    return Path(configured).expanduser() if configured else Path.home() / ".quirq"


def settings_dir() -> Path:
    """``<state root>/settings/``."""
    return quirq_state_dir() / "settings"


def secrets_dir() -> Path:
    """``<state root>/secrets/``."""
    return quirq_state_dir() / "secrets"


# Memo for the realpath walk inside :func:`xo_projects_root`. Keyed on
# everything the resolution depends on, so an env change is a miss, not a stale
# hit.
_ROOT_RESOLUTION_CACHE: dict[tuple[str, str, str], Path] = {}
_ROOT_RESOLUTION_CACHE_MAX = 64


def resolved_root(raw: str) -> Path:
    """``Path(raw).expanduser().resolve()``, with the realpath walk memoized."""
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute():
        return expanded.resolve()
    key = (raw, os.environ.get("HOME", ""), os.environ.get("USERPROFILE", ""))
    hit = _ROOT_RESOLUTION_CACHE.get(key)
    if hit is not None:
        return hit
    resolved = expanded.resolve()
    # Bounded: a long-lived process only ever sees one or two roots; a test
    # suite churns through temp dirs.
    if len(_ROOT_RESOLUTION_CACHE) >= _ROOT_RESOLUTION_CACHE_MAX:
        _ROOT_RESOLUTION_CACHE.clear()
    _ROOT_RESOLUTION_CACHE[key] = resolved
    return resolved


def xo_projects_root() -> Path:
    """User-facing projects directory.

    Sourced from ``XO_PROJECTS_ROOT`` env var; defaults to the home directory
    (``~``). Created on read so callers never have to guard for first-run.
    """
    raw = (os.getenv(ENV_PROJECTS_ROOT, "") or "").strip() or "~"
    root = resolved_root(raw)
    # Create-on-read is a contract other callers depend on, so the check stays
    # on every call — but it is now a single stat instead of a mkdir that fails
    # with EEXIST *plus* the is_dir() stat pathlib does to decide whether
    # EEXIST was acceptable.
    if not root.is_dir():
        root.mkdir(parents=True, exist_ok=True)
    return root
