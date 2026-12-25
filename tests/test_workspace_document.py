"""The merged session telemetry is a real file, materialised by the watcher.

``sessions.json`` is derived state, so it lives under ``~/.quirq/cache/`` and is
served at ``GET /xo/sessions.json``. ``<XO root>/.xo/`` holds only the documents
a clone would want. The copies older versions left there are swept, because a
stale derived file in the synced tier is machine-local telemetry that would
travel in the backup tarball.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from services.cowork_agent import project_layout
from services.cowork_agent.visualizer.workspace import views


ROOT = Path(__file__).resolve().parents[1]


def _env(tmp: str) -> dict:
    """Both roots, always. The view lands under the state root, so a
    test that pins only ``XO_PROJECTS_ROOT`` writes into the developer's
    real ``~/.quirq``."""
    return {
        "XO_PROJECTS_ROOT": str(Path(tmp) / "projects"),
        "QUIRQ_STATE_ROOT": str(Path(tmp) / ".quirq"),
    }


def _workspace(tmp: str) -> Path:
    root = Path(tmp) / "projects"
    for name in ("alpha", "beta"):
        (root / name / ".xo").mkdir(parents=True)
        (root / name / ".xo" / "project.json").write_text(
            json.dumps({"schema": 1, "name": name}), encoding="utf-8"
        )
        (root / name / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    return root


def _telemetry() -> dict:
    return {"meta": {"generated_at": datetime.now(timezone.utc).isoformat()}, "sessions": [{"id": "s1"}]}


def _builder(**kwargs):
    kwargs = kwargs or {"side_effect": _telemetry}
    return patch("services.cowork_agent.visualizer.session_telemetry.build_session_telemetry", **kwargs)


class WorkspaceViewFileTests(unittest.TestCase):
    def test_a_tick_writes_only_the_sessions_view_into_the_runtime_tier(self) -> None:
        """The workspace graph and dashboard went with the old UI: a tick must
        not write them, and must not delete what an older version left."""
        with tempfile.TemporaryDirectory() as tmp:
            root = _workspace(tmp)
            runtime = Path(tmp) / ".quirq" / "cache"
            runtime.mkdir(parents=True)
            (runtime / "graph.json").write_text("{}", encoding="utf-8")
            with patch.dict(os.environ, _env(tmp), clear=False), _builder():
                views._last_build = 0.0
                views.apply(force=True)
                self.assertEqual(views.view_path("sessions"), runtime / "sessions.json")
                names = sorted(p.name for p in runtime.glob("*.json"))
                left = (runtime / "graph.json").read_text(encoding="utf-8")
                synced = sorted(p.name for p in (root / ".xo").glob("*.json"))
                sessions_dir = project_layout.workspace_sessions_dir()

        self.assertEqual(names, ["graph.json", "sessions.json"])
        self.assertEqual(left, "{}")
        self.assertEqual(synced, [])
        self.assertEqual(sessions_dir, runtime / "sessions")

    def test_scaffold_creates_the_file_before_the_first_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _workspace(tmp)
            with patch.dict(os.environ, _env(tmp), clear=False):
                views.scaffold()
                self.assertTrue(views.view_path("sessions").is_file())
                # a placeholder reads as missing, so a route rebuilds it
                payload, _age = views.read("sessions")
                self.assertIsNone(payload)

    def test_a_failed_builder_leaves_the_previous_file(self) -> None:
        """Stale beats absent: a route can say how old a file is, it cannot
        invent one."""
        with tempfile.TemporaryDirectory() as tmp:
            _workspace(tmp)
            with patch.dict(os.environ, _env(tmp), clear=False):
                with _builder():
                    self.assertIsNotNone(views.build("sessions"))
                good, _ = views.read("sessions")
                self.assertIsNotNone(good)
                with _builder(side_effect=RuntimeError("query exploded")):
                    self.assertIsNone(views.build("sessions"))
                after, _ = views.read("sessions")

        self.assertEqual(after, good)

    def test_read_reports_staleness_so_the_route_rebuilds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _workspace(tmp)
            with patch.dict(os.environ, _env(tmp), clear=False), _builder():
                views.build("sessions")
                fresh, age = views.read("sessions", max_age_s=3600)
                self.assertIsNotNone(fresh)
                self.assertIsNotNone(age)
                stale, _ = views.read("sessions", max_age_s=-1)
                self.assertIsNone(stale)

    def test_concurrent_callers_share_one_build(self) -> None:
        started, release, calls = threading.Event(), threading.Event(), []

        def build():
            calls.append(1)
            started.set()
            release.wait(5)
            return _telemetry()

        with tempfile.TemporaryDirectory() as tmp:
            _workspace(tmp)
            with patch.dict(os.environ, _env(tmp), clear=False), _builder(side_effect=build), \
                    ThreadPoolExecutor(2) as pool:
                leader = pool.submit(views.build, "sessions")
                self.assertTrue(started.wait(5))
                follower = pool.submit(views.build, "sessions")
                time.sleep(0.1)
                release.set()
                self.assertEqual(leader.result(5), follower.result(5))
        self.assertEqual(len(calls), 1)

    def test_the_expensive_sink_self_throttles(self) -> None:
        """The watcher ticks every second; the view queries every runtime's
        telemetry, so it must not rebuild on every tick.

        The window is pinned wide and HOME is pointed at the temp dir:
        ``apply()`` stamps ``_last_build`` before it builds, and the sessions
        view scans the session stores under the real ``$HOME``, so on a
        developer machine with a large ``~/.claude`` the first build could
        outlast the default 30 s window and make the second call due again —
        a wall-clock flake, and a hermeticity leak besides."""
        with tempfile.TemporaryDirectory() as tmp:
            root = _workspace(tmp)
            with patch.dict(
                os.environ,
                {
                    **_env(tmp),
                    "XO_VIEWS_REFRESH_S": "3600",
                    "HOME": tmp,
                },
                clear=False,
            ):
                # The first tick should always build: ``_last_build`` starts at
                # 0.0 in-process and must not be treated as a recent build on a
                # freshly booted host where monotonic() is still small.
                views._last_build = 0.0
                self.assertTrue(views.apply())     # first tick builds
                self.assertFalse(views.apply())    # second is not due


class AbandonedWorkspaceStateTests(unittest.TestCase):
    """T20's other half: what the move leaves behind in the synced tier.

    A stale derived file in ``<XO root>/.xo/`` is not cosmetic. That directory
    is the synced tier — T21 force-includes it in the backup tarball — so a
    ``timeline.jsonl`` or session index abandoned there is this machine's
    telemetry travelling to every other machine and every restore, which is
    exactly what R-TIER exists to prevent. A frozen ``dashboard.json`` sitting
    where a reader used to look is the other failure: silent, and indefinite.

    Snapshots are deleted; **history is moved**. ``timeline.jsonl`` is
    append-only and is fed only by the live watcher tick, so unlinking it would
    drop every event recorded before the upgrade with nothing able to rebuild
    them — the project tier relocates the same file (T21) and the workspace
    tier now matches it.
    """

    def _dot_xo(self, tmp: str) -> Path:
        root = Path(tmp) / "projects" / ".xo"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _pre_t20_tree(self, tmp: str) -> Path:
        """Everything a pre-T20 build wrote into the workspace ``.xo/``,
        alongside the three records that stay."""
        xo = self._dot_xo(tmp)
        for name in ("dashboard.json", "sessions.json", "stats.json",
                     "space.json", "projects.json", "xo.json"):
            (xo / name).write_text(json.dumps({"schema": 1}), encoding="utf-8")
        (xo / "activity.json").write_text(
            json.dumps({"schema": 1, "open_sessions": []}), encoding="utf-8"
        )
        (xo / "timeline.jsonl").write_text("{}\n", encoding="utf-8")
        # sinks/timeline.py rotates to timeline.<stamp>.jsonl and keeps 5
        (xo / "timeline.20260825T120000Z.jsonl").write_text("{}\n", encoding="utf-8")
        (xo / "sessions").mkdir(exist_ok=True)
        (xo / "sessions" / "sessionslist.json").write_text("{}", encoding="utf-8")
        (xo / "sessions" / "sessions-augment.json").write_text(
            json.dumps({"schema": 2, "sessions": {}}), encoding="utf-8"
        )
        return xo

    def test_the_sweep_leaves_only_the_three_synced_documents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _workspace(tmp)
            xo = self._pre_t20_tree(tmp)
            with patch.dict(os.environ, _env(tmp), clear=False):
                removed = views.sweep_abandoned(force=True)
                left = sorted(p.name for p in xo.iterdir())

        self.assertEqual(left, ["projects.json", "space.json", "xo.json"])
        # activity.json is named by T20 explicitly: nothing has written it
        # since workspace_activity_path() moved to ~/.quirq/cache/activity/.
        self.assertIn("activity.json", removed)
        self.assertIn("sessions/", removed)
        # Moved, not unlinked — reported as such so a reader of the log can
        # tell the two outcomes apart.
        self.assertIn("timeline.20260825T120000Z.jsonl -> runtime tier", removed)
        self.assertIn("timeline.jsonl -> runtime tier", removed)

    def test_a_tick_sweeps_and_the_records_survive_it(self) -> None:
        """``apply`` is the watcher's entry point, so the sweep has to happen
        there — and it must not touch ``space.json``, which since T14 is the
        durable Space *record* sharing a directory with the views' old home."""
        with tempfile.TemporaryDirectory() as tmp:
            _workspace(tmp)
            xo = self._pre_t20_tree(tmp)
            (xo / "space.json").write_text(
                json.dumps({"schema": 2, "pid": "keep-me"}), encoding="utf-8"
            )
            with patch.dict(os.environ, _env(tmp), clear=False):
                views._SWEPT.discard(str(xo))
                views._last_build = 0.0
                views.apply(force=True)
                left = sorted(p.name for p in xo.iterdir())
                record = json.loads((xo / "space.json").read_text(encoding="utf-8"))

        self.assertEqual(left, ["projects.json", "space.json", "xo.json"])
        self.assertEqual(record["pid"], "keep-me")

    def test_the_sweep_moves_history_instead_of_dropping_it(self) -> None:
        """The regression this guards: ``timeline.jsonl`` was swept with the
        snapshots. Nothing rebuilds the workspace timeline — the watcher only
        appends events as they happen — so deleting it silently truncated
        every pre-upgrade event out of the Space timeline."""
        with tempfile.TemporaryDirectory() as tmp:
            _workspace(tmp)
            xo = self._pre_t20_tree(tmp)
            (xo / "timeline.jsonl").write_text(
                json.dumps({"ts": "2026-01-01T00:00:00Z", "type": "session.first_seen"})
                + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, _env(tmp), clear=False):
                views._SWEPT.discard(str(xo))
                views.sweep_abandoned(force=True)
                moved = project_layout.workspace_timeline_path()
                self.assertTrue(moved.is_file(), "history was dropped, not moved")
                self.assertIn("2026-01-01T00:00:00Z", moved.read_text(encoding="utf-8"))
                self.assertFalse((xo / "timeline.jsonl").exists())

                # Destination wins, exactly as the project-tier migration does:
                # a stale copy reappearing must not overwrite the newer log.
                (xo / "timeline.jsonl").write_text(
                    json.dumps({"ts": "stale", "type": "x"}) + "\n", encoding="utf-8"
                )
                views.sweep_abandoned(force=True)
                self.assertNotIn("stale", moved.read_text(encoding="utf-8"))
                self.assertFalse((xo / "timeline.jsonl").exists())

    def test_the_sweep_is_idempotent_and_runs_once_per_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _workspace(tmp)
            xo = self._pre_t20_tree(tmp)
            with patch.dict(os.environ, _env(tmp), clear=False):
                views._SWEPT.discard(str(xo))
                first = views.sweep_abandoned()
                second = views.sweep_abandoned()
                third = views.sweep_abandoned(force=True)

        self.assertTrue(first)
        self.assertEqual(second, [])   # remembered, so not even stat'ed again
        self.assertEqual(third, [])    # forced, but there is nothing left

    def test_a_missing_workspace_dir_is_not_remembered_as_swept(self) -> None:
        """A fresh install has no ``<XO root>/.xo/`` at all. Marking that root
        done would mean a restore that drops a pre-T20 tree there later in the
        same process is never cleaned."""
        with tempfile.TemporaryDirectory() as tmp:
            _workspace(tmp)
            with patch.dict(os.environ, _env(tmp), clear=False):
                self.assertEqual(views.sweep_abandoned(), [])
                xo = self._pre_t20_tree(tmp)
                self.assertIn("dashboard.json", views.sweep_abandoned())
                left = sorted(p.name for p in xo.iterdir())

        self.assertEqual(left, ["projects.json", "space.json", "xo.json"])


class XoDataRouteTests(unittest.TestCase):
    def test_the_route_serves_the_file_and_never_builds_in_the_event_loop(self) -> None:
        router = (ROOT / "routers" / "xo_data.py").read_text(encoding="utf-8")

        self.assertEqual(re.findall(r'@router\.get\("([^"]+)"\)', router), ["/sessions.json"])
        self.assertIn('APIRouter(prefix="/xo"', router)
        self.assertIn("views.read", router)
        self.assertIn("asyncio.to_thread(views.build", router)
        # an allowlist, not a static mount of the whole state directory
        self.assertNotIn("StaticFiles", router)

        main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
        self.assertIn("app.include_router(xo_data_router)", main)


if __name__ == "__main__":
    unittest.main()
