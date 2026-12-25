"""Timeline lines carry ``pid``, and reading a timeline must keep them.

The Inbox's timeline feeder reads the Space timeline through its scope, and a
project's timeline is read the same way.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.core.paths import project_layout
from app.services.projects import scopes

PROJECT = "demo"
PID = "7deb4a22-0789-497d-9399-a2272579fa06"
LINE = {
    "ts": "2026-09-14T13:52:49Z", "type": "todo.added", "pid": PID,
    "session_id": "_project", "runtime": "r",
    "todo": {"id": "abcd1234", "content": "x", "status": "pending"},
}


class TimelineReadTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        env = patch.dict(os.environ, {
            "XO_PROJECTS_ROOT": str(base / "projects"),
            "QUIRQ_STATE_ROOT": str(base / "state"),
            "QUIRQ_COMMAND_LOG": "off",
        })
        env.start()
        self.addCleanup(env.stop)
        xo = base / "projects" / PROJECT / ".xo"
        xo.mkdir(parents=True)
        (xo / "project.json").write_text(json.dumps({
            "schema": 2, "pid": PID, "name": PROJECT,
            "owner_user_id": "local", "created_at": "2026-09-14T10:00:00Z",
        }), encoding="utf-8")
        runtime = project_layout.runtime_dir_for_project(PROJECT, create=True)
        (runtime / "timeline.jsonl").write_text(json.dumps(LINE) + "\n", encoding="utf-8")
        project_layout.workspace_timeline_path().write_text(
            json.dumps({**LINE, "project_id": PROJECT}) + "\n", encoding="utf-8",
        )

    def test_the_project_timeline_keeps_a_lines_pid(self) -> None:
        [event] = scopes.resolve_scope("xo-projects-visualizer", PROJECT).read_timeline(limit=10)
        self.assertEqual(event["pid"], PID)

    def test_the_space_timeline_keeps_a_lines_pid(self) -> None:
        [event] = scopes.resolve_scope("xo-workspace-visualizer").read_timeline(limit=10)
        self.assertEqual((event["pid"], event["project_id"]), (PID, PROJECT))

    def test_work_item_lines_from_older_versions_still_read_and_filter(self) -> None:
        line = {"ts": "2026-09-14T13:53:00Z", "type": "workitem.assigned", "pid": PID,
                "workitem_id": "22222222-2222-4222-8222-222222222222", "assignee": None}
        path = project_layout.runtime_dir_for_project(PROJECT) / "timeline.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
        events = scopes.resolve_scope("xo-projects-visualizer", PROJECT).read_timeline(
            limit=10, types=frozenset({"workitem.assigned"}))
        self.assertEqual(events, [line])


if __name__ == "__main__":
    unittest.main()
