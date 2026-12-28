"""A project's deploy.json: what may be in it, reading it and writing it."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from app.services.launchpad.events import Stop
from app.services.launchpad.flow import flow
from app.services.launchpad.formats import APP_ID_RE, ENV_RE, FULL_RE, HEALTH_RE, NAME_RE, REMOTE_RE, SLUG_RE
from app.core.storage.atomic_write import write_json_atomic

CONFIG_NAME = "deploy.json"
CONFIG_MAX_BYTES = 64 * 1024
CONFIG_KEYS = ("schema", "name", "app_id", "slug", "url", "workflow", "repo", "port", "health_path", "size",
               "storage", "env")
POINTER_KEYS = ("app_id", "slug", "url", "workflow")


# ── deploy.json ───────────────────────────────────────────────────────────

def _branch_ok(value: Any) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 200 and not value.startswith(("-", "/"))
            and not value.endswith(("/", ".lock", ".")) and ".." not in value and "//" not in value
            and re.fullmatch(r"[A-Za-z0-9._/-]+", value) is not None)


def size_names() -> list[str]:
    return [s["name"] for s in flow()["sizes"]["tiers"]]


def size_name(value: str | None) -> str | None:
    """``xo.small`` for ``small`` or ``xo.small``; None for an unknown size."""
    if not isinstance(value, str) or not value.strip():
        return None
    name = value.strip().lower()
    name = name if name.startswith("xo.") else "xo." + name
    return name if name in size_names() else None


def storage_ok(path: Any) -> bool:
    return (isinstance(path, str) and path.startswith("/") and path != "/" and ".." not in path
            and len(path) <= 200 and re.fullmatch(r"/[A-Za-z0-9._/-]+", path) is not None)


def storage_gb(value: Any) -> int | None:
    """Launchpad's ``2Gi`` (or a number) as whole GB."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    match = re.fullmatch(r"(\d+)(?:Gi|G|GB)?", str(value or "").strip())
    return int(match.group(1)) if match else None


def _text(pattern: re.Pattern[str]) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, str) and pattern.fullmatch(value) is not None


def _whole(low: int, high: int) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


#: deploy.json's fields: what each takes (null is an absent one), and what to say otherwise.
CONFIG_RULES: tuple[tuple[str, Callable[[Any], bool], str], ...] = (
    ("app_id", _text(APP_ID_RE), "app_id is not a Launchpad app id"),
    ("slug", _text(SLUG_RE), "slug is not a Launchpad slug"),
    ("url", _text(re.compile(r"https?://.*", re.DOTALL)), "url must be an http(s) URL"),
    ("workflow", _text(re.compile(r"launchpad-[a-z0-9-]+\.ya?ml")), "workflow must be the file name launchpad-<slug>.yml"),
    ("repo", lambda value: isinstance(value, dict), "repo must be an object"),
    ("port", _whole(1, 65535), "port must be a number from 1 to 65535"),
    ("health_path", _text(HEALTH_RE), "health_path must start with / and have no spaces, or be null"),
    ("size", lambda value: value in size_names(), "size must be one of " + ", ".join(size_names())),
    ("storage", lambda value: isinstance(value, dict) and storage_ok(value.get("path")),
     "storage.path must be an absolute path other than /, without .."),
    ("env", lambda value: isinstance(value, list), "env must be a list of {name, sensitive}"),
)
REPO_RULES: tuple[tuple[str, Callable[[Any], bool], str], ...] = (
    ("remote", _text(REMOTE_RE), "repo.remote is not a git remote name"),
    ("branch", _branch_ok, "repo.branch is not a branch name"),
)


def validate_config(data: Any) -> list[str]:
    """What is wrong with a deploy.json document; empty when it is valid."""
    if not isinstance(data, dict):
        return ["it must be a JSON object"]

    def broken(values: dict[str, Any], rules: tuple) -> list[str]:
        return [error for key, ok, error in rules if values.get(key) is not None and not ok(values[key])]

    errors = [] if data.get("schema", 1) == 1 else ["schema must be 1"]
    if "name" in data and not _text(NAME_RE)(data["name"]):
        errors.append("name must be 1-25 lowercase letters, digits or hyphens")
    errors += broken(data, CONFIG_RULES)
    repo, storage, env = data.get("repo"), data.get("storage"), data.get("env")
    if isinstance(repo, dict):
        if not _text(FULL_RE)(repo.get("full_name")):
            errors.append("repo.full_name must be owner/name")
        errors += broken(repo, REPO_RULES)
    elif data.get("app_id"):
        errors.append("app_id needs repo: the GitHub repo the app builds from")
    if isinstance(storage, dict) and storage.get("size_gb") is not None and not _whole(1, 20)(storage["size_gb"]):
        errors.append("storage.size_gb must be a number from 1 to 20")
    for i, item in enumerate(env if isinstance(env, list) else []):
        if not isinstance(item, dict) or not _text(ENV_RE)(item.get("name")):
            errors.append(f"env[{i}] needs a name made of letters, digits and _")
            continue
        extra = len(set(item) - {"name", "sensitive"})
        if extra:
            # The keys themselves are not repeated: they are the project's text, and this message
            # reaches the deploy agent's brief.
            errors.append(f"env[{i}] may hold only name and sensitive ({extra} other key{'' if extra == 1 else 's'} "
                          "found): values go to Launchpad, never into the repo")
        if not isinstance(item.get("sensitive", False), bool):
            errors.append(f"env[{i}].sensitive must be true or false")
    return errors


def read_config(project: Path) -> tuple[dict[str, Any] | None, str | None]:
    """``(config, None)``, ``(None, None)`` when there is none, or
    ``(None, error)`` when the file is unreadable or invalid."""
    path = project / CONFIG_NAME
    if not path.exists() and not path.is_symlink():
        return None, None
    try:
        if path.is_symlink() or not path.is_file():
            return None, "deploy.json must be a regular file"
        if path.stat().st_size > CONFIG_MAX_BYTES:
            return None, "deploy.json is too large"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        return None, f"deploy.json cannot be read ({exc.__class__.__name__})"
    except ValueError as exc:
        return None, f"deploy.json is not valid JSON ({exc})"
    errors = validate_config(data)
    return (None, "; ".join(errors)) if errors else (data, None)


def ordered_config(data: dict[str, Any]) -> dict[str, Any]:
    out = {"schema": 1}
    for key in CONFIG_KEYS[1:]:
        if key in data:
            out[key] = data[key]
    out.update({k: v for k, v in data.items() if k not in out})
    return out


def write_config(project: Path, data: dict[str, Any]) -> bool:
    """Write deploy.json atomically; False when it already says exactly that."""
    data = ordered_config(data)
    errors = validate_config(data)
    if errors:
        raise Stop("config_invalid", "deploy.json would not be valid: " + "; ".join(errors))
    if read_config(project)[0] == data:
        return False
    write_json_atomic(project / CONFIG_NAME, data)
    return True
