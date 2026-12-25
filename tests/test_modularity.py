"""The modularity invariant (DEVELOPING.md §6): core code never names an agent.

**Agent names are discovered, never listed here:** every ``config/agents/<name>/``
with a manifest and every ``services/cowork_agent/adapters/<name>/`` package,
plus each manifest's CLI ``binary`` where it isn't the agent's name (the code
says ``claude`` and ``agy`` as often as their agents' names).

**Core** is every Python file git tracks or would track (new files included;
ignored ones such as ``venv/`` not), except:
- the agent-owned trees, ``adapters/<agent>/`` and ``config/agents/<agent>/``,
  where agent code belongs;
- ``tests/``, which tests each adapter against its own fake by design (the
  conformance suite, a fake CLI per protocol): an agent named there never
  makes the broker branch on it.
``scripts/`` and ``plugins/`` are core: they ship with the Space and serve
whichever agent runs.

**Naming** is an agent's name or CLI as a whole word (any case; ``_``, ``-``,
a space or a camelCase step as the word break, so ``codex_setup``,
``ClaudeCode`` and ``CODEX_HOME`` count, ``strategy`` doesn't), in code
(a string, an identifier, an attribute, a def or class, an argument or
keyword, an import) or in prose (a docstring, a comment). Prose counts because
a comment that explains one agent sits on code that serves one agent. The file
name ``CLAUDE.md`` doesn't count: like ``AGENTS.md``, it is a project's file.

``ALLOWED`` is DEVELOPING.md §6's allowlist, exactly. ``LEAVING`` holds the
code another change removes, with the step that does; it only shrinks. An entry
of either that no longer matches anything fails too, so it gets taken off.
What this test can't see, core code that serves one agent without naming it,
``tests/test_agent_only_code.py`` finds. Run:
``venv/bin/python -m pytest -q tests/test_modularity.py``.
"""

from __future__ import annotations

import ast
import functools
import io
import json
import re
import subprocess
import tokenize
import unittest
from pathlib import Path
from typing import Iterable

from tests.required_tools import clean_env, require_tools

REPO = Path(__file__).resolve().parent.parent
ADAPTERS = "services/cowork_agent/adapters"
CONFIGS = "config/agents"
#: A project's instructions file, which several CLIs read.
INSTRUCTIONS_FILE = "CLAUDE.md"
#: DEVELOPING.md §6's exceptions, as (path, word, why). A path ending in ``/``
#: is a folder.
ALLOWED = (
    ("plugins/quirq/", "codex", "this plugin exists for that one CLI and its app: the packager copies the plugin "
                                "folder the CLI reads, the bridge says how that CLI shows an answer"),
)
#: (file, top-level name, or "" for the whole file) -> the step of the
#: refactor that removes it. Not exceptions: nothing may be added here.
LEAVING: dict[tuple[str, str], str] = {
    ("server.py", ""): "step 5b moves its comments and code to startup/ and routers/; step 2 removes /debug/ai-auth",
    ("routers/cowork_agent/config.py", "list_models"): "step 4 removes GET /api/models",
    ("routers/cowork_agent/misc.py", ""): "step 2 removes this file",
    ("services/cowork_agent/xo_cowork_state.py", ""): "step 2 removes this file",
    ("services/cowork_agent/visualizer/sources/base.py", ""): "step 2 removes this file",
    ("routers/cowork_agent/chat.py", ""): "step 4 removes the older chat path, and rewrites this file",
    ("services/cowork_agent/adapters/base.py", ""): "step 4 removes the older chat path",
    ("services/cowork_agent/registry/settings.py", "CLAUDE_COWORK_DIR"): "step 4 removes the older chat path",
}


def agents() -> tuple[set[str], set[str]]:
    """(agent names, CLI names that aren't an agent's name), from the tree."""
    names = {p.name for p in (REPO / CONFIGS).iterdir() if (p / "manifest.json").is_file()}
    names |= {p.name for p in (REPO / ADAPTERS).iterdir() if (p / "__init__.py").is_file()}
    clis = set()
    for manifest in (REPO / CONFIGS).glob("*/manifest.json"):
        binary = json.loads(manifest.read_text(encoding="utf-8")).get("binary")
        if binary and binary not in names:
            clis.add(binary)
    return names, clis


def word_pattern(words: Iterable[str]) -> tuple[re.Pattern, list[str]]:
    """One pattern for every word, longest first (``claude_code`` before
    ``claude``); group ``i + 1`` is ``words[i]``."""
    ordered = sorted(words, key=len, reverse=True)

    def spelled(word: str) -> str:
        return r"[_\- ]?".join("".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else re.escape(c) for c in part)
                               for part in word.split("_"))
    starts = r"(?:(?<![A-Za-z0-9])|(?<=[a-z0-9])(?=[A-Z]))"
    return re.compile(starts + "(?:" + "|".join(f"({spelled(w)})" for w in ordered) + r")(?![a-z0-9])"), ordered


def python_files(git: str) -> list[str]:
    """Every Python file git tracks or would track."""
    listed = subprocess.run([git, "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "*.py"],
                            cwd=REPO, env=clean_env(), capture_output=True, text=True, timeout=60)
    if listed.returncode != 0:
        raise RuntimeError(f"git can't list the repository's files ({listed.stderr.strip()}); run this from a checkout")
    return [name for name in sorted(set(filter(None, listed.stdout.split("\0")))) if (REPO / name).is_file()]


def owner(name: str, agents: set[str]) -> str | None:
    """The agent whose folder holds the file ``name``, or None for core."""
    for tree in (ADAPTERS, CONFIGS):
        folder, slash, _rest = name.removeprefix(f"{tree}/").partition("/")
        if name.startswith(f"{tree}/") and slash and folder in agents:
            return folder
    return None


def core_files(git: str, owners: set[str]) -> list[str]:
    return [name for name in python_files(git) if not name.startswith("tests/") and owner(name, owners) is None]


def namings(source: str, pattern: re.Pattern, words: list[str]) -> list[tuple[int, str, str]]:
    """Each (line, word, where) in ``source`` that names one of ``words``."""
    tree = ast.parse(source)
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                  and node.body and isinstance(node.body[0], ast.Expr)
                  and isinstance(node.body[0].value, ast.Constant) and isinstance(node.body[0].value.value, str)}
    texts: list[tuple[int, int, str, str]] = [                  # (first line, last line, where, text)
        (token.start[0], token.start[0], "comment", token.string)
        for token in tokenize.generate_tokens(io.StringIO(source).readline) if token.type == tokenize.COMMENT]
    for node in ast.walk(tree):
        found: list[tuple[str, str]] = []
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append(("docstring" if id(node) in docstrings else "string", node.value))
        elif isinstance(node, ast.Name):
            found.append(("name", node.id))
        elif isinstance(node, ast.Attribute):
            found.append(("attribute", node.attr))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.append(("definition", node.name))
        elif isinstance(node, ast.arg):
            found.append(("argument", node.arg))
        elif isinstance(node, ast.keyword) and node.arg:
            found.append(("keyword", node.arg))
        elif isinstance(node, ast.alias):
            found.extend(("import", text) for text in (node.name, node.asname) if text)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append(("import", node.module))
        texts.extend((node.lineno, node.end_lineno or node.lineno, where, text) for where, text in found)
    out = set()
    for first, last, where, text in texts:
        for m in pattern.finditer(text):
            if not text.startswith(INSTRUCTIONS_FILE, m.start()):
                out.add((min(first + text.count("\n", 0, m.start()), last), words[m.lastindex - 1], where))
    return sorted(out)


def top_level(source: str) -> dict[int, str]:
    """Line -> the name defined at the top of the file that the line is part of."""
    out: dict[int, str] = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first, name = min([node.lineno, *(d.lineno for d in node.decorator_list)]), node.name
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if not isinstance(target, ast.Name):
                continue
            first, name = node.lineno, target.id
        else:
            continue
        out.update(dict.fromkeys(range(first, node.end_lineno + 1), name))
    return out


@functools.cache
def scan(git: str) -> list[tuple[str, str, int, str, str]]:
    """Every naming in core: (file, top-level name or "", line, word, where)."""
    names, clis = agents()
    pattern, words = word_pattern(names | clis)
    out = []
    for name in core_files(git, names):
        source = (REPO / name).read_text(encoding="utf-8")
        found = namings(source, pattern, words)
        inside = top_level(source) if found else {}
        out.extend((name, inside.get(line, ""), line, word, where) for line, word, where in found)
    return out


def allows(path: str, word: str, file: str, named: str) -> bool:
    return word == named and (file.startswith(path) if path.endswith("/") else file == path)


class ModularityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.found = scan(require_tools(self, "git")["git"])

    def test_core_names_no_agent(self) -> None:
        new = [f"  {file}:{line}: {word} ({where})" for file, name, line, word, where in self.found
               if not any(allows(path, allowed, file, word) for path, allowed, _why in ALLOWED)
               and (file, name) not in LEAVING and (file, "") not in LEAVING]
        if new:
            self.fail("core names an agent. In code, reach it through the capability loader, its manifest or the "
                      "runtime contract's features; in a comment or docstring, say what is special without the name "
                      "(DEVELOPING.md §6):\n" + "\n".join(new))

    def test_every_entry_still_applies(self) -> None:
        for path, word, why in ALLOWED:
            with self.subTest(path=path, word=word):
                self.assertTrue(any(allows(path, word, file, named) for file, _n, _l, named, _w in self.found),
                                f"{path} no longer names {word} ({why}): take it off ALLOWED and DEVELOPING.md §6")
        for (file, name), step in LEAVING.items():
            with self.subTest(file=file, name=name):
                self.assertTrue(any(file == f and name in ("", n) for f, n, _l, _w, _where in self.found),
                                f"{file} {name} no longer names an agent ({step}): take it off LEAVING")

    def test_the_guard_reads_code_and_prose_as_meant(self) -> None:
        pattern, words = word_pattern({"claude_code", "claude", "codex", "openclaw", "agy"})
        source = '''
"""A module docstring may not say
codex, on whichever line."""
import openclaw_bridge                      # nor may a comment say agy
from x import ClaudeCodeAdapter as agy_adapter
def run(codex_home, **kw):
    """Nor a function's: Claude Code."""
    strategy = conn.cursor()                # strategy, CLAUDE.md and openclawed are fine
    if kw.get("agent") == "claude":
        return OpenClawGateway(CODEX_HOME=1).recodexed
#: codex-like
NAME = "a # codex in a string is one naming"
'''
        self.assertEqual(namings(source, pattern, words), [
            (3, "codex", "docstring"), (4, "agy", "comment"), (4, "openclaw", "import"),
            (5, "agy", "import"), (5, "claude_code", "import"), (6, "codex", "argument"),
            (7, "claude_code", "docstring"), (9, "claude", "string"),
            (10, "codex", "keyword"), (10, "openclaw", "name"),
            (11, "codex", "comment"), (12, "codex", "string")])
        inside = top_level(source)
        self.assertEqual([inside.get(line, "") for line in (3, 6, 10, 11, 12)], ["", "run", "run", "", "NAME"])

    def test_an_agents_own_folder_is_not_core(self) -> None:
        for file, expected in (("services/cowork_agent/adapters/codex/a/b.py", "codex"),
                               ("config/agents/codex/setup.py", "codex"),
                               ("services/cowork_agent/adapters/codex.py", None),
                               ("services/cowork_agent/adapters/shared/a.py", None),
                               ("services/codex/a.py", None)):
            with self.subTest(file=file):
                self.assertEqual(owner(file, {"codex"}), expected)


if __name__ == "__main__":
    unittest.main()
