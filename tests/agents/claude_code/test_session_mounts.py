from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.agents.claude_code import activity_source as activity_source
from app.core.paths import project_index
from app.agents.shared.sessions.jsonl_tail import OffsetStore


class SessionMountTests(unittest.TestCase):
    def test_host_workspace_cwd_maps_to_container_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            container_root = Path(tmp) / "container-projects"
            container_root.mkdir()
            with (
                patch.object(
                    project_index,
                    "xo_projects_root",
                    return_value=container_root,
                ),
                patch.dict(
                    os.environ,
                    {"QUIRQ_HOST_PROJECTS_ROOT": "/Users/example/xo-projects"},
                ),
            ):
                project_id = project_index.project_id_for_cwd(
                    "/Users/example/xo-projects/demo/src"
                )
        self.assertEqual(project_id, "demo")

    def test_claude_discovery_checks_host_encoded_project_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            native_projects = root / ".claude" / "projects"
            container_projects = root / "container-projects"
            host_projects = Path("/Users/example/xo-projects")
            encoded = str(host_projects / "demo").replace("/", "-")
            log_dir = native_projects / encoded
            log_dir.mkdir(parents=True)
            jsonl = log_dir / "session.jsonl"
            jsonl.write_text("{}\n", encoding="utf-8")

            source = activity_source.Source(
                offsets=OffsetStore(root / "offsets.json")
            )
            with (
                patch.object(
                    activity_source,
                    "_CLAUDE_PROJECTS_DIR",
                    native_projects,
                ),
                patch.object(
                    activity_source,
                    "xo_projects_root",
                    return_value=container_projects,
                ),
                patch.object(
                    activity_source,
                    "list_project_ids",
                    return_value=["demo"],
                ),
                patch.object(
                    activity_source,
                    "iter_sessionslist_rows",
                    return_value=[],
                ),
                patch.dict(
                    os.environ,
                    {"QUIRQ_HOST_PROJECTS_ROOT": str(host_projects)},
                ),
            ):
                discovered = list(source._discover_jsonls())

        self.assertEqual(discovered, [("demo", jsonl)])


if __name__ == "__main__":
    unittest.main()
