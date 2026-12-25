"""The layers of ``app/`` and what each may use.

    routers, workers -> services -> db, integrations, agents -> core -> utils

A route never touches the database, a service knows nothing about web requests, and an agent uses no other agent. ``KNOWN`` holds the
imports that still break the rule. It only gets shorter: a new one fails here, and so does one that is gone but still listed.
``python -m tests.repo.test_structure`` prints today's.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOWER = {"core", "utils"}
MAY_USE = {
    "routers": {"routers", "schemas", "middleware", "services", "integrations", "agents"} | LOWER,
    "workers": {"workers", "services", "db", "integrations", "agents"} | LOWER,
    "schemas": {"schemas", "services", "agents"} | LOWER,
    "middleware": {"middleware"} | LOWER,
    "services": {"services", "db", "integrations", "agents"} | LOWER,
    "db": {"db"} | LOWER,
    "integrations": {"integrations"} | LOWER,
    "agents": {"agents"} | LOWER,
    "core": LOWER,
    "utils": {"utils"},
}
#: Files that put the program together may use everything.
TOP = {"main", "lifespan", "__init__"}

KNOWN = {
    ("app/agents/shared/lifecycle/operations.py", "app.services.engine"),
    ("app/agents/shared/usage/project_events.py", "app.services.usage"),
    ("app/core/identity/space.py", "app.routers.auth"),
    ("app/core/paths/project_layout.py", "app.services.projects.metadata.xo_structure"),
    ("app/core/secrets_file.py", "app.agents.shared.registry.manifests"),
    ("app/db/repositories/intents.py", "app.services.engine.session"),
    ("app/integrations/composio/mcp.py", "app.agents.shared.registry.manifests"),
    ("app/integrations/github/common.py", "app.services.issues.sync"),
    ("app/integrations/github/git_auth.py", "app.services.backup.config"),
    ("app/integrations/swarm_api/_http.py", "app.routers.auth"),
    ("app/services/doctor/liveness.py", "app.routers.auth"),
    ("app/services/usage/daily_report.py", "app.routers.auth"),
    ("app/services/usage/native.py", "app.routers.projects._activity_presenter"),
    ("app/services/usage/native.py", "app.schemas.projects.activity"),
    ("app/workers/sign_in.py", "app.routers.auth"),
    ("app/workers/usage_report.py", "app.routers.auth"),
}


def imports(path: Path) -> set[str]:
    """The modules of ``app`` a file imports, wherever the import stands."""
    package = path.relative_to(REPO).with_suffix("").parts[:-1]
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            up = package[: len(package) - node.level + 1] if node.level else ()
            base = ".".join((*up, *([node.module] if node.module else [])))
            found |= {f"{base}.{alias.name}" for alias in node.names}
    return {name for name in found if name.startswith("app.")}


def module(name: str) -> str:
    """``app.core.redact.redact`` -> ``app.core.redact``: the part of a name that is a file or a folder."""
    parts = name.split(".")
    while not ((path := REPO.joinpath(*parts)).is_dir() or path.with_suffix(".py").is_file()):
        parts.pop()
    return ".".join(parts)


def wrong() -> set[tuple[str, str]]:
    found = set()
    for path in sorted((REPO / "app").rglob("*.py")):
        file = path.relative_to(REPO).as_posix()
        layer, *rest = path.relative_to(REPO).with_suffix("").parts[1:]
        if layer in TOP or "/plugin/" in file or "/template/" in file:
            continue
        for name in map(module, imports(path)):
            parts = name.split(".")
            if len(parts) < 2:
                continue
            if parts[1] not in MAY_USE["routers" if layer == "agents" and rest[1:] == ["routes"] else layer]:   # an agent's own routes
                found.add((file, name))
            elif layer == parts[1] == "agents" and len(parts) > 2 and parts[2] not in ("shared", rest[0]):
                found.add((file, name))
    return found


class StructureTests(unittest.TestCase):
    def test_every_part_uses_only_the_parts_below_it(self) -> None:
        self.assertEqual(sorted(wrong() - KNOWN), [], "these imports point the wrong way")

    def test_the_list_of_known_ones_is_up_to_date(self) -> None:
        self.assertEqual(sorted(KNOWN - wrong()), [], "gone: take them off KNOWN")

    def test_every_folder_is_a_known_layer(self) -> None:
        folders = {path.name for path in (REPO / "app").iterdir() if path.is_dir() and path.name != "__pycache__"}
        self.assertEqual(sorted(folders - set(MAY_USE)), [])


if __name__ == "__main__":
    for pair in sorted(wrong()):
        print(f"    {pair},".replace("'", '"'))
