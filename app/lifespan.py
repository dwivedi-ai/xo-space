"""What starts with the server and what stops with it, in which order.

:data:`START` runs top to bottom before the first request is answered,
:data:`STOP` top to bottom after the last one. Each entry is a small step below;
the background tasks among them are in ``app/workers/``. The order is held by
``tests/test_start_stop_order.py``: what a step needs has to come before it.

A step that only costs a feature when it fails says so and lets the server
start; one that raises stops the start.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import shutil
import sys
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import FastAPI

from app.core import cli_paths
from app.core.config import STAGE
from app.core.paths import REPO_ROOT, quirq_state_dir, xo_projects_root
from app.workers import hosted_installs, sign_in
from app.workers.registry import Workers
from routers.auth.auth import get_auth_state, get_auth_token
from services.swarm_api import base_url as swarm_base_url

#: How long a busy thread may keep the others waiting (Python's own default is
#: 5 ms). Saving one step of an agent passes between the event loop and the
#: store's thread many times, and waits this long at each: with a few busy
#: threads at 5 ms, every chat fell further and further behind its agent. A
#: calm server pays nothing; threads that compete get up to about a third less
#: done while they do.
THREAD_SWITCH_S = 0.0005


class Running:
    """What one run of the server has started, for the steps that stop it."""

    def __init__(self) -> None:
        self.workers = Workers()
        #: Set while the sign-in from a start link still waits for XO.
        self.sign_in: Optional[asyncio.Task] = None
        self.advisory: Any = None
        #: The parts of the agent engine; set as they are made, so a start that
        #: fails half-way still stops what there is.
        self.engine: Optional[SimpleNamespace] = None
        self.restore_exit_signals: Optional[Callable[[], None]] = None


Step = Callable[[Running], Awaitable[None]]


# ── Start ─────────────────────────────────────────────────────────────────────


def _write_install_pointer() -> None:
    """Record where this install lives so local clients (the Claude Code
    plugin, support tooling) can find it without scanning the filesystem.

    One fixed path, dynamic contents: ~/.config/quirq/install.json (XDG
    honoured), rewritten on every boot because it is a last-known-location
    hint, not configuration: port fallbacks and relocated roots must show
    up here. Consumers verify the recorded paths still exist before
    trusting them, so a stale file after an uninstall is harmless.
    """
    try:
        config_home = Path(
            os.getenv("XDG_CONFIG_HOME", "").strip() or Path.home() / ".config"
        )
        pointer_dir = config_home / "quirq"
        pointer_dir.mkdir(parents=True, exist_ok=True)
        pointer = {
            "repo_dir": str(REPO_ROOT),
            "projects_root": str(xo_projects_root()),
            "state_root": str(quirq_state_dir()),
            "host": os.getenv("HOST", "127.0.0.1"),
            "port": int(os.getenv("PORT", "5002")),
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        (pointer_dir / "install.json").write_text(json.dumps(pointer, indent=2) + "\n")
    except Exception as e:
        print(f"⚠️ Could not write install pointer (non-fatal): {e}")


async def switch_threads_often(running: Running) -> None:
    sys.setswitchinterval(THREAD_SWITCH_S)


async def install_pointer(running: Running) -> None:
    """Early: the pointer must exist even if a later step fails, so a
    half-started install is still discoverable."""
    _write_install_pointer()


async def state_layout(running: Running) -> None:
    """Move machine-local files from where earlier releases kept them into the
    state root's folders (services/storage/migrations.py), before agent
    setup, the watcher or any poller reads or writes one. Never raises."""
    try:
        from services.storage.migrations import migrate_layout
        moves = migrate_layout()
        if moves:
            print(f"   State layout: moved {len(moves)} file(s) or folder(s) into place")
    except Exception as exc:
        print(f"⚠️ State layout migration skipped (non-fatal): {exc}")


async def ui_writer_key(running: Running) -> None:
    """The key the coworker UI's proxy adds to a file save
    (services/project_files/writer_key.py): made before traffic, so the
    proxy finds it on its first save."""
    try:
        from services.project_files import writer_key
        writer_key.ensure()
    except Exception as exc:
        print(f"⚠️ UI writer key not made (saving project files is refused until it is): {exc}")


async def old_mcp_folders(running: Running) -> None:
    """Drop the per-turn Claude Code mcp.json folders left by versions before
    storm PR 19 (their chat path wrote one per turn, with the loopback Composio
    proxy URL, and a crash or hard kill could leave it). Storm's sessions keep
    theirs in their own run folder. Kept for one release."""
    tmp_root = Path(os.getenv("XO_MCP_TMP_ROOT", "/tmp/xo-cowork"))
    if tmp_root.exists():
        for child in tmp_root.iterdir():
            shutil.rmtree(child, ignore_errors=True)


async def hosted_set_up(running: Running) -> None:
    """The agents a hosted Space drives. Waited for, so no request is accepted
    before the agent it is meant for is installed and configured. The shared
    tools (rclone, gh, gnupg) come before the checks below that need them."""
    hosted_installs._run_agent_setup()
    await hosted_installs._install_template_runtime()
    hosted_installs._install_shared_deps()


async def say_what_starts(running: Running) -> None:
    print("🚀 Starting XO Space API Server...")
    print(f"   Chat API: {swarm_base_url()}")
    token = get_auth_token()
    source = get_auth_state().get("token_source", "none")
    print(f"   Chat API auth: {'enabled (' + source + ')' if token else 'not set'}")
    print(f"   Stage: {STAGE}")
    cli_paths.say()


async def start_link(running: Running) -> None:
    running.sign_in = await sign_in.sign_in_from_start_link()


# Composio identity is strictly per-request: the UI carries a session id,
# and each agent config carries that user's opaque MCP proxy token. There is
# no process-wide "instance user" to prime. See services/cowork_agent/composio/identity.py.


async def rclone(running: Running) -> None:
    """The daemon of the gdrive/onedrive connectors; non-fatal if rclone isn't installed."""
    try:
        from services.cowork_agent.connectors.gdrive import ensure_rclone_running
        await ensure_rclone_running()
        print("   rclone daemon: started for gdrive/onedrive connectors")
    except Exception as exc:
        print(f"⚠️ rclone startup skipped (non-fatal): {exc}")


async def gnupg(running: Running) -> None:
    """Only looks (xo-projects-sync needs it), so a missing tool shows here
    and not first as a confused 500 on the first /setup attempt."""
    try:
        from services.cowork_agent.xo_projects_sync.crypto import check_gpg_available
        check_gpg_available()
        print("   gnupg: available (xo-projects-sync ready)")
    except Exception as exc:
        print(f"⚠️ gnupg not available: xo-projects-sync /setup will return 500 until installed: {exc}")


async def bundled_skills(running: Running) -> None:
    """Install the checkout's own skills into every agent's skill folder."""
    try:
        from services.cowork_agent.skill_installer import install_xo_skills
        install_xo_skills()
    except Exception as exc:
        print(f"⚠️ Skill install failed (non-fatal): {exc}")


async def xo_json(running: Running) -> None:
    """Write <projects root>/.xo/xo.json (static defaults), then seed its live status in the background."""
    try:
        from services.xo_manifest import write_static_manifest
        await write_static_manifest()
    except Exception as exc:
        print(f"⚠️ xo.json: setup failed (non-fatal): {exc}")
        return
    running.workers.start("xo.json status")


async def tier_migration(running: Running) -> None:
    """One-time (docs/syncplan.md §9, T21)."""
    try:
        from services.cowork_agent.visualizer.migrate import migrate_runtime_layout
        migrated = migrate_runtime_layout()
        if migrated:
            print(f"   Tier migration: updated {migrated} project(s)")
    except Exception as e:
        print(f"⚠️ Tier migration skipped (non-fatal): {e}")


async def advisory(running: Running) -> None:
    """The space advisory: live facts on usage, paid usage, the machine and
    each session, read with no model call (services/advisory). Before the
    engine, which pushes what its turns see into it. Without it its routes
    answer with every fact unknown."""
    try:
        from services import advisory as service
        running.advisory = service.current()
        running.advisory.start()
        print("   Space advisory: sampling the machine, reading usage with no model call")
    except Exception as e:
        print(f"⚠️ Space advisory failed to start (non-fatal): {e}")


async def project_files(running: Running) -> None:
    """The events Space says as files change, and the watcher that sees every
    change (one per project with a viewer or a running session). Space-level:
    they run with or without an agent engine."""
    from services.project_files import events
    from services.project_files.watch import watch
    events.start(asyncio.get_running_loop())
    watch.start(asyncio.get_running_loop())


async def agent_engine(running: Running) -> None:
    """Storm's engine: lock, store, boot recovery, then admission, all under
    the state root (QUIRQ_STATE_ROOT when set). Non-fatal: a lock held by
    another server or an unusable store makes its routes answer 503.

    The event stream's bus is registered at boot, so it hears everything
    from the first admission, then bound to the engine. The review queue is
    the person's: every ask reaches them through it. The worktrees ready a
    thread's checkout before its process starts, and sweep daily; Made
    records what threads made, and copies what they shared before a tree
    goes, and the file versions attribute what a turn wrote to it (and
    carry Space's file events on the project's chat); each thread gets a one-sentence summary as its turns end, and
    what a turn shared after its last message joins that message. The
    integrity check looks at a session's config files before each turn and
    at each input end, and reports what changed. A project coordinator's
    turn starts with what its threads did since its last one. Agent jobs
    run from here on: the scheduler hands their fires to storm."""
    try:
        from services.cowork_agent.storm import chats as storm_chats
        from services.cowork_agent.storm import jobs as storm_jobs, runtime_policy
        from services.cowork_agent.storm import stream as storm_stream
        from services.cowork_agent.storm.chats.conversation import Conversation
        from services.cowork_agent.storm.chats.digest import SinceLastTurn
        from services.cowork_agent.storm.chats.recycle import Replacement
        from services.cowork_agent.storm.review import queue as storm_review
        from services.cowork_agent.storm.review.integrity_watch import IntegrityWatch
        from services.cowork_agent.storm.chats.shared import LateShares
        from services.cowork_agent.storm.chats.summaries import Summaries
        from services.cowork_agent.storm.file_versions import FileVersions
        from services.cowork_agent.storm.made import Made
        from services.cowork_agent.storm.person_edits import PersonEdits
        from services.cowork_agent.storm.worktrees.service import Worktrees
        running.engine = parts = SimpleNamespace(
            stream=storm_stream, chats=storm_chats, jobs=storm_jobs, review=storm_review,
            trees=None, made=None, file_versions=None, summaries=None, late_shares=None, integrity=None)
        bus = storm_stream.listener()
        parts.trees = trees = Worktrees()
        parts.made = made = Made()
        parts.file_versions = file_versions = FileVersions()
        parts.summaries = summaries = Summaries()
        parts.late_shares = late_shares = LateShares()
        parts.integrity = integrity = IntegrityWatch()
        if (engine := await storm_review.boot(listeners=[bus], preparers=[trees],
                                              checks=[integrity],
                                              notes=[Replacement(), PersonEdits(), SinceLastTurn()],
                                              conversation=Conversation())) is not None:
            await runtime_policy.load(engine)
            # once the Space default is known, before work can start
            await hosted_installs._install_default_runtime()
            chats = storm_chats.boot(engine, storm_review.current())
            storm_jobs.boot(chats)
            print("   Storm engine: running")
            trees.start(engine)
            made.start(engine)
            trees.before_removal.append(made.before_removal)
            file_versions.start(engine)
            made.after_turn.append(file_versions.after_turn)
            summaries.start(engine)
            late_shares.start(engine)
            integrity.start(engine)
            await storm_stream.attach(bus, engine)
            running.restore_exit_signals = storm_stream.end_streams_on_exit_signal(asyncio.get_running_loop())
        else:
            bus.close()
    except Exception as e:
        print(f"⚠️ Storm engine failed to start (non-fatal): {e}")


async def loop_watchdog(running: Running) -> None:
    """Logs the stack of whatever blocks the event loop for QUIRQ_LOOP_STALL_S
    (default 2 s; 0 turns it off): every request freezes while it does."""
    from services import loop_watchdog as watchdog
    if watchdog.start() is not None:
        print(f"   Loop watchdog: logs stalls of {watchdog.threshold_s():g}s or more")


def worker(name: str) -> Step:
    """The step that starts one background task of ``app/workers/registry.py``."""
    async def start(running: Running) -> None:
        running.workers.start(name)
    return start


START: tuple[Step, ...] = (
    switch_threads_often,
    install_pointer,
    state_layout,
    ui_writer_key,
    old_mcp_folders,
    hosted_set_up,
    say_what_starts,
    start_link,
    rclone,
    gnupg,
    bundled_skills,
    worker("startup skills"),
    worker("gateway reconcile"),
    xo_json,
    worker("usage"),
    worker("usage sync"),
    tier_migration,
    worker("github poller"),
    worker("connections poller"),
    worker("watcher"),
    worker("storage upkeep"),
    worker("relay poller"),
    advisory,
    project_files,
    agent_engine,
    loop_watchdog,
)


# ── Stop ──────────────────────────────────────────────────────────────────────


async def stop_loop_watchdog(running: Running) -> None:
    from services import loop_watchdog as watchdog
    await watchdog.stop()


async def stop_advisory(running: Running) -> None:
    if running.advisory is not None:
        await running.advisory.stop()


async def stop_what_writes_files(running: Running) -> None:
    """End storm's open streams (they hold connections open), then stop the
    worktrees' sweep and what records files, before the file events go."""
    parts = running.engine
    if parts is not None:
        parts.stream.detach()
    if running.restore_exit_signals is not None:
        running.restore_exit_signals()
    if parts is None:
        return
    if parts.trees is not None:
        await parts.trees.stop()
    if parts.made is not None:
        await parts.made.stop()
    if parts.file_versions is not None and parts.file_versions.engine is not None:
        await parts.file_versions.stop()


async def stop_project_files(running: Running) -> None:
    from services.project_files import events
    from services.project_files.watch import watch
    await watch.stop()
    await events.stop()


async def stop_agent_engine(running: Running) -> None:
    """The integrity checks and the review queue, then storm's CLI processes
    (a held approval is parked), before the loop goes away."""
    parts = running.engine
    if parts is None:
        return
    for part in (parts.summaries, parts.late_shares, parts.integrity):
        if part is not None:
            await part.stop()
    await parts.jobs.shutdown()
    await parts.chats.shutdown()
    try:
        await parts.review.shutdown()
    except Exception as e:
        print(f"⚠️ Storm engine did not stop cleanly: {e}")


async def stop_terminals(running: Running) -> None:
    """Hang up the browser terminals and everything started in them. The kernel
    hangs up the shells when this process exits anyway, but not every shell
    passes that on to its background jobs."""
    try:
        from services.terminal.sessions import registry
        await asyncio.wait_for(registry.close_all(grace=1.0), timeout=5)
    except Exception as e:
        print(f"⚠️ Terminals did not all close (non-fatal): {e}")


async def stop_launchpad(running: Running) -> None:
    """Stop Launchpad deploys and watches: their events go to this process, so
    they cannot outlive it. A stopped deploy is safe to run again."""
    try:
        from services.launchpad import runs
        await asyncio.wait_for(runs.shutdown(), timeout=10)
    except Exception as e:
        print(f"⚠️ Launchpad runs did not all stop (non-fatal): {e}")


async def stop_clones(running: Running) -> None:
    """Stop running clones: git is this process's child, and its staging
    folder is removed as it stops."""
    try:
        from services import project_clones
        await project_clones.shutdown()
    except Exception as e:
        print(f"⚠️ Clones did not all stop (non-fatal): {e}")


async def stop_workers(running: Running) -> None:
    """In the order of ``app/workers/registry.STOP_ORDER``."""
    await running.workers.stop()


async def stop_sign_in(running: Running) -> None:
    if running.sign_in is not None:
        running.sign_in.cancel()
        await asyncio.wait({running.sign_in})


STOP: tuple[Step, ...] = (
    stop_loop_watchdog,
    stop_advisory,
    stop_what_writes_files,
    stop_project_files,
    stop_agent_engine,
    stop_terminals,
    stop_launchpad,
    stop_clones,
    stop_workers,
    stop_sign_in,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Runs :data:`START`, serves, runs :data:`STOP`."""
    running = Running()
    for step in START:
        await step(running)

    yield

    for step in STOP:
        await step(running)
    print("👋 Shutting down XO Space API Server...")
