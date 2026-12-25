"""Only ``app/db`` holds SQL on Space's database. This holds for the chats, the
approvals, the rules, the plain chat answers, the notices and the stream's
replay: they call a function of ``app/db/repositories`` instead."""

import ast
import re
import unittest
from pathlib import Path

from app.db.repositories import approvals, chat_sessions
from services.cowork_agent.storm.review import items
from services.cowork_agent.storm.store import db

REPO = Path(__file__).resolve().parents[1]
#: Every file of this one's folder is read, so a new file is covered too.
CHATS = "services/cowork_agent/storm/chats/__init__.py"
FILES = (
    "services/cowork_agent/storm/review/queue.py",
    "services/cowork_agent/storm/review/rule_store.py",
    "services/cowork_agent/storm/review/loops.py",
    "services/cowork_agent/storm/review/integrity_watch.py",
    "services/cowork_agent/storm/plain.py",
    "services/cowork_agent/storm/notices.py",
    "services/cowork_agent/storm/stream/replay.py",
)
#: Its SQL goes when the file itself does.
LEAVING = ("services/cowork_agent/storm/chats/work.py",)
RUNS_SQL = ("execute", "executemany", "executescript")
SQL = re.compile(r"^\s*(SELECT|INSERT( OR \w+)? INTO|UPDATE \S+ SET|DELETE FROM|WITH \w+ ?(\([^)]*\) ?)?AS|PRAGMA|"
                 r"(CREATE|DROP|ALTER) (TABLE|INDEX)|(NOT )?EXISTS ?\(|(WHERE|ORDER BY|(LEFT )?JOIN) \S+)")


def sql_in(source: str) -> list[tuple[int, str]]:
    """``(line, what)`` of every statement run, and every SQL text, in ``source``; a docstring is no SQL text."""
    tree = ast.parse(source)
    alone = {n.value for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in RUNS_SQL:
            found.append((node.lineno, f".{node.func.attr}(…)"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in alone:
            if SQL.match(node.value):
                found.append((node.lineno, " ".join(node.value.split())[:60]))
    return sorted(found)


class SqlOnlyInRepositories(unittest.TestCase):
    def test_the_logic_holds_no_sql(self) -> None:
        leaving = {REPO / name for name in LEAVING}
        paths = [p for p in sorted((REPO / CHATS).parent.glob("*.py")) if p not in leaving]
        paths += [REPO / name for name in FILES]
        self.assertGreater(len(paths), len(FILES) + 1)
        left = [f"{path.relative_to(REPO)}:{line} {what}"
                for path in paths for line, what in sql_in(path.read_text(encoding="utf-8"))]
        self.assertEqual(left, [], "Move this SQL to a function in app/db/repositories/ and call it")

    def test_the_columns_are_in_the_order_they_are_read(self) -> None:
        """The store's ``event_from_row`` and the approvals' ``items.view`` read these rows with lists of their own."""
        self.assertEqual(chat_sessions.EVENT_COLUMNS, db.EVENT_COLUMNS)
        self.assertEqual(approvals.ITEM_COLUMNS, items.COLUMNS)

    def test_the_check_sees_sql(self) -> None:
        for source in ('row = conn.execute(QUERY).fetchone()', 'w.tx.conn.executemany(q, rows)',
                       'Q = "SELECT id FROM chats"', 'q = f"UPDATE chats SET {sets} WHERE id = ?"',
                       'q = "INSERT INTO chats (id) VALUES (?)"', 'q = "DELETE FROM chats"'):
            self.assertTrue(sql_in(source), source)

    def test_plain_words_are_no_sql(self) -> None:
        self.assertEqual(sql_in('"""SELECT in a docstring."""\nwhy = "Select a chat, or update it"\n'), [])


if __name__ == "__main__":
    unittest.main()
