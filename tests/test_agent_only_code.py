"""Core code serves every agent (DEVELOPING.md §6): nothing in it is there for one.

``tests/test_modularity.py`` finds core code that *names* an agent. This test
finds what serves one agent without naming it, two ways:

* **names**: every function, class and value at the top of a core file is
  followed to whatever uses it, through other core names too. One whose every
  use ends in the same agent's folder belongs in that folder.
* **settings**: a key that only one agent's ``config/agents/<name>/*.json``
  has, and that core code reads, is that agent's business in the core.

An agent is a folder: ``services/cowork_agent/adapters/<name>/`` or
``config/agents/<name>/``. Core is every other Python file, except ``tests/``,
``scripts/`` and ``plugins/``, which don't count as users either. A name nobody
uses isn't reported: it is dead code, not one agent's.

``STAYS`` and ``STAYS_SETTINGS`` say what is generic although one agent uses it
today, and why. An entry that no longer matches fails, so it gets taken off.
Run: ``venv/bin/python -m pytest -q tests/test_agent_only_code.py``.
"""

from __future__ import annotations

import ast
import collections
import functools
import json
import unittest
from typing import Iterable, Mapping, NamedTuple

from tests.required_tools import require_tools
from tests.test_modularity import ADAPTERS, CONFIGS, REPO, agents, owner, python_files

NOT_READ = ("tests/", "scripts/", "plugins/")
#: What a decorator that registers a route calls: ``@router.get(...)``.
ROUTES = {"get", "post", "put", "patch", "delete", "head", "options", "api_route", "websocket", "middleware",
          "exception_handler", "on_event"}
CORE = ""  # a user that is no agent

#: (file, name) -> why it stays in the core although one agent uses it.
STAYS: dict[tuple[str, str], str] = {}
#: (file, key) -> why the core reads a setting that one agent's files have.
STAYS_SETTINGS: dict[tuple[str, str], str] = {
    ("services/cowork_agent/registry/agent_registry.py", "own_dirs"): "which more folders are the agent's own",
    ("services/cowork_agent/registry/agent_registry.py", "aliases"): "other names a person may use for the agent",
    ("services/cowork_agent/registry/agent_registry.py", "safe_boot"): "which agent a Space starts on when nothing "
                                                                       "is configured; one answers for all",
    ("services/cowork_agent/registry/agent_registry.py", "hosted_path"): "where a hosted Space keeps the agent's "
                                                                         "command, when it isn't on PATH",
    ("services/cowork_agent/adapters/contract.py", "aliases"): "the other names of a model, for every agent",
    ("services/cowork_agent/connectors/composio/mcp.py", "path_in_home"): "where an agent keeps its list of tool servers",
    ("services/cowork_agent/connectors/composio/mcp.py", "home_env"): "the setting that can move that folder",
    ("services/cowork_agent/connectors/composio/mcp.py", "prune"): "which old entries are taken out of that list first",
    ("routers/cowork_agent/channels.py", "defaults"): "what a field gets when the person leaves it empty",
    ("routers/cowork_agent/config.py", "settings_env"): "whether a provider's key goes into the agent's settings file; "
                                                        "the agent's own settings_env.py writes it",
    ("services/telemetry/pricing.py", "from_2027"): "a price that changes on a date",
}
#: Keys of one agent's files that the core also uses for other things.
EVERYDAY = {"auth", "method", "mode", "model", "note", "type"}

Name = tuple[str, str]  # (file, name)


class Imports(NamedTuple):
    names: dict[str, Name]        # a name in this file -> the (file, name) it was imported from
    modules: dict[str, str]       # a name, or a dotted path -> the file of the module it stands for


class Read(NamedTuple):
    """What the checks need from one file, so that its syntax tree isn't kept."""

    imports: Imports
    lines: dict[str, int]                                       # a name at its top -> the line
    #: per statement at its top: the names it defines (none for a route or loose code), the
    #: names it uses, and the (dotted path, name) of the attributes it uses
    blocks: list[tuple[list[str], set[str], set[tuple[str, str]]]]
    keys: dict[str, int]                                        # a setting it reads -> the line


def module_of(file: str) -> str:
    return file.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def defined(node: ast.stmt) -> list[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return [t.id for t in targets if isinstance(t, ast.Name)]
    return []


def is_route(node: ast.stmt) -> bool:
    return any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in ROUTES
               for d in getattr(node, "decorator_list", ()))


def imports_of(file: str, nodes: Iterable[ast.AST], modules: Mapping[str, str]) -> Imports:
    out = Imports({}, {})
    package = module_of(file) if file.endswith("/__init__.py") else module_of(file).rpartition(".")[0]
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in modules:
                    out.modules[alias.asname or alias.name] = modules[alias.name]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                above = package.split(".")
                base = ".".join(above[: len(above) - node.level + 1] + ([base] if base else []))
            for alias in node.names:
                if f"{base}.{alias.name}" in modules:
                    out.modules[alias.asname or alias.name] = modules[f"{base}.{alias.name}"]
                elif base in modules:
                    out.names[alias.asname or alias.name] = (modules[base], alias.name)
    return out


def dotted(node: ast.expr) -> str:
    """``a.b.c`` for that chain of attributes, else ""."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ""


def key_read(node: ast.AST) -> str | None:
    """The key in ``x.get("key")``, ``x["key"]`` or ``"key" in x``."""
    key = None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "pop"):
        key = node.args[0] if node.args else None
    elif isinstance(node, ast.Subscript):
        key = node.slice
    elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
        key = node.left
    return key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else None


def read(file: str, source: str, modules: Mapping[str, str]) -> Read:
    tree = ast.parse(source)
    out = Read(imports_of(file, ast.walk(tree), modules), {}, [], {})
    for top in tree.body:
        own = defined(top)
        for name in own:
            out.lines.setdefault(name, top.lineno)
        names: set[str] = set()
        attributes: set[tuple[str, str]] = set()
        for node in ast.walk(top):
            key = key_read(node)
            if key is not None:
                out.keys.setdefault(key, node.lineno)
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                attributes.add((dotted(node.value), node.attr))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) > 8:
                names.add(node.value)                           # a name looked up by its text
        if not isinstance(top, (ast.Import, ast.ImportFrom)) and own[:1] != ["__all__"]:
            out.blocks.append(([] if is_route(top) else own, names - set(own), attributes))
    return out


def read_all(sources: Iterable[tuple[str, str]], files: Iterable[str]) -> dict[str, Read]:
    modules = {module_of(file): file for file in files}
    return {file: read(file, source, modules) for file, source in sources}


def one_agent_names(reads: Mapping[str, Read], agent_names: set[str]) -> dict[Name, tuple[int, str]]:
    """Every name of a core file that serves one agent only -> (its line, the agent)."""

    def origin(name: Name) -> Name:
        """Where a name that files pass on is defined."""
        seen = set()
        while name not in seen and name[0] in reads and name[1] not in reads[name[0]].lines \
                and name[1] in reads[name[0]].imports.names:
            seen.add(name)
            name = reads[name[0]].imports.names[name[1]]
        return name

    users: dict[Name, set[str | Name]] = {
        (file, name): set() for file, found in reads.items() if owner(file, agent_names) is None for name in found.lines}

    def use(name: Name, by: Iterable[str | Name]) -> None:
        name = origin(name)
        if name in users:
            users[name].update(u for u in by if u != name)

    for file, found in reads.items():
        agent = owner(file, agent_names)
        if agent:                                               # an import is a use here: the folder is one unit
            for name in found.imports.names.values():
                use(name, [agent])
        for own, names, attributes in found.blocks:
            by: list[str | Name] = [agent] if agent else [(file, name) for name in own] or [CORE]
            for name in names:
                use((file, name), by)
            for path, name in attributes:
                if path in found.imports.modules:
                    use((found.imports.modules[path], name), by)

    # Nobody uses it: dead code, or used in a way this can't see. Then it counts as the core's own.
    serves = {name: {u for u in by if isinstance(u, str)} if by else {CORE} for name, by in users.items()}
    settled = False
    while not settled:                                          # who uses a name also uses what that name uses
        settled = True
        for name, by in users.items():
            more = set().union(*(serves[u] for u in by if not isinstance(u, str)))
            if not more <= serves[name]:
                serves[name] |= more
                settled = False
    return {(file, name): (reads[file].lines[name], *served) for (file, name), served in serves.items()
            if len(served) == 1 and served != {CORE}}


def one_agent_settings(reads: Mapping[str, Read], configs: Mapping[str, list],
                       agent_names: set[str]) -> dict[Name, tuple[int, str]]:
    """Every (core file, key) where the core reads a key only one agent's files have -> (line, the agent)."""
    has: dict[str, set[str]] = collections.defaultdict(set)

    def keys(value, agent: str) -> None:
        if isinstance(value, dict):
            for key, inner in value.items():
                has[key].add(agent)
                keys(inner, agent)
        elif isinstance(value, list):
            for inner in value:
                keys(inner, agent)

    for agent, documents in configs.items():
        keys(documents, agent)
    return {(file, key): (line, *has[key]) for file, found in reads.items() if owner(file, agent_names) is None
            for key, line in found.keys.items() if len(has.get(key, ())) == 1}


@functools.cache
def scan(git: str) -> tuple[dict[Name, tuple[int, str]], dict[Name, tuple[int, str]]]:
    names, _clis = agents()
    files = [file for file in python_files(git) if not file.startswith(NOT_READ)]
    reads = read_all(((file, (REPO / file).read_text(encoding="utf-8")) for file in files), files)
    configs = {name: [json.loads(path.read_text(encoding="utf-8")) for path in sorted((REPO / CONFIGS / name).glob("*.json"))]
               for name in names}
    return one_agent_names(reads, names), one_agent_settings(reads, configs, names)


def listed(found: Mapping[Name, tuple[int, str]], stays: Mapping[Name, str]) -> str:
    return "\n".join(f"  {file}:{line}: {name} ({agent})" for (file, name), (line, agent) in sorted(found.items())
                     if (file, name) not in stays)


class AgentOnlyCodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.names, settings = scan(require_tools(self, "git")["git"])
        self.settings = {key: found for key, found in settings.items() if key[1] not in EVERYDAY}

    def test_no_core_name_serves_one_agent(self) -> None:
        new = listed(self.names, STAYS)
        if new:
            self.fail("core code that only one agent uses. Move it into that agent's folder, and reach it through the "
                      "capability loader when the core asks for it (DEVELOPING.md §6):\n" + new)

    def test_the_core_reads_no_setting_only_one_agent_has(self) -> None:
        new = listed(self.settings, STAYS_SETTINGS)
        if new:
            self.fail("the core reads a setting only one agent has. Read it in that agent's folder; if it is a "
                      "question for every agent, say so in STAYS_SETTINGS (DEVELOPING.md §6):\n" + new)

    def test_every_entry_still_applies(self) -> None:
        for stays, found in ((STAYS, self.names), (STAYS_SETTINGS, self.settings)):
            for key in stays:
                with self.subTest(key=key):
                    self.assertIn(key, found, "no longer serves one agent only: take it off the list")

    def test_the_guard_finds_what_it_should(self) -> None:
        a, b = f"{ADAPTERS}/a/x.py", f"{ADAPTERS}/b/x.py"
        sources = {
            "core.py": "def one(): return helper()\ndef helper(): return 1\ndef both(): return 2\n"
                       "def unused(): return 3\ndef own(): return 4\nVALUE = own()\n"
                       "def ask(m): return m.get('only_a'), m.get('shared')\nask({})\n",
            a: "from core import one, both\none(); both()\n",
            b: "import core\ncore.both()\n"}
        reads = read_all(sources.items(), list(sources))
        self.assertEqual({name: agent for (_f, name), (_l, agent) in one_agent_names(reads, {"a", "b"}).items()},
                         {"one": "a", "helper": "a"})
        self.assertEqual(one_agent_settings(reads, {"a": [{"only_a": 1, "shared": 1}], "b": [{"shared": 2}]}, {"a", "b"}),
                         {("core.py", "only_a"): (7, "a")})
