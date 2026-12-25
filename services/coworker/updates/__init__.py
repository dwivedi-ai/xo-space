"""Settings > Updates in the coworker UI: check the installed xo-space and
xo-coworker against a branch, and update both. Two kinds of install:

**A normal one** is a git checkout, compared with its own ``origin`` and
fast-forwarded (``checkout.py``), and the xo-coworker build that checkout
names (``services/ui_build``), which has no branches to choose from. An
update is ``checkout_runner.py``.

**The hosted image's** are copies in ``/opt``. Whether one is
up to date is measured, never remembered: its files are compared with the
branch head's (``git_safe.files_differ_from``), so the answer holds however
the files got there. An update is ``runner.sh`` beside this file: it
downloads and builds first, then copies into ``/opt``, checks the copy the
same way, and restarts both servers the way the workspace's startup script
does. It runs in its own session, so it outlives the backend it restarts,
and one at a time (a lock in the runs folder). There is no rollback:
``/opt`` is rebuilt from the image whenever the space restarts, so a
restart puts the shipped version back.

GitHub is read only when someone asks (a check or an update); nothing here
runs in the background. Each run keeps its ``state.json`` (phase, message)
and ``log`` under ``<state root>/updates/runs/<run_id>/``.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import secrets
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from services.coworker.updates import checkout
from services.errors import ServiceError
from services.git_safe import GitFailed, files_differ_from, ls_remote_heads
from utils.commands import spawn_detached
from utils.runtime_env import quirq_state_dir

#: The checkout this server runs from.
REPO_ROOT = Path(__file__).resolve().parents[3]
SPACE_REPO = "https://github.com/quirq-ai/xo-space.git"
COWORKER_REPO = "https://github.com/sharmasuraj0123/xo-coworker.git"
SPACE_DIR = Path("/opt/xo-space")
COWORKER_DIR = Path("/opt/xo-cowork/frontend")
RUNNER = Path(__file__).resolve().parent / "runner.sh"
#: Run folders kept; older ones are removed when an update starts.
KEEP_RUNS = 10
_NAMES = {"space": "xo-space", "coworker": "xo-coworker"}
_DONE = frozenset({"ok", "failed"})
#: A normal install takes the UI's build its Space names, so the UI follows one line.
_UI_BRANCH = "main"
#: When this server started, to tell a restart that worked from one that didn't.
_STARTED = time.time()


def _hosted() -> bool:
    """Whether this is the workspace image, whose copies in ``/opt`` ``runner.sh`` updates."""
    return REPO_ROOT.resolve() == SPACE_DIR.resolve() and COWORKER_DIR.is_dir()


def _repos() -> dict[str, tuple[str, Path]]:
    """Each repository's remote and install folder (read when called, so tests can move them)."""
    return {"space": (SPACE_REPO, SPACE_DIR), "coworker": (COWORKER_REPO, COWORKER_DIR)}


def _runs_dir() -> Path:
    return quirq_state_dir() / "updates" / "runs"


async def _github(what):
    """Await a GitHub read; its failure as ``github_unreachable`` (502)."""
    try:
        return await what
    except GitFailed as exc:
        raise ServiceError("github_unreachable", f"Couldn't read from GitHub ({exc.message}). "
                                                 "Check the internet connection and try again.", status=502) from exc


def running() -> bool:
    """Whether an update holds the runs' lock now."""
    lock = _runs_dir() / "lock"
    try:
        fd = os.open(lock, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


async def _heads() -> dict[str, dict[str, str]]:
    repos = _repos()
    found = await _github(asyncio.gather(*(ls_remote_heads(url) for url, _ in repos.values())))
    return dict(zip(repos, found))


async def status(space_branch: str = "main", coworker_branch: str = "main") -> dict:
    """Per repository: the chosen branch's latest commit, how many of its
    files the install doesn't hold exactly (``changed_files``),
    ``update_available`` and the branches to choose from. ``latest`` is None
    for a branch the repository doesn't have."""
    if not _hosted():
        return await asyncio.to_thread(_checkout_status, space_branch, coworker_branch)
    heads, repos = await _heads(), _repos()
    chosen = {"space": space_branch, "coworker": coworker_branch}
    measured = await _github(asyncio.gather(*(
        files_differ_from(url, chosen[key], folder) for key, (url, folder) in repos.items()
        if chosen[key] in heads[key])))
    differ = dict(zip((key for key in repos if chosen[key] in heads[key]), measured))
    answer: dict = {}
    for key, branch in chosen.items():
        latest, changed = differ.get(key, (None, []))
        answer[key] = {"branch": branch, "latest": latest, "changed_files": len(changed),
                       "update_available": latest is not None and bool(changed), "branches": sorted(heads[key])}
    answer["update_available"] = answer["space"]["update_available"] or answer["coworker"]["update_available"]
    answer["running"] = running()
    return answer


async def apply(space_branch: str = "main", coworker_branch: str = "main", reinstall: bool = False) -> str:
    """Start an update of both repositories to these branches; the run's id.
    ``reinstall`` installs both even where nothing differs.
    ``update_running`` (409) while one runs, ``unknown_branch`` (422) for a
    branch its repository doesn't have, ``github_unreachable`` (502). A
    normal install also refuses (409) what it couldn't undo: ``local_changes``
    and ``diverged``."""
    if running():
        raise ServiceError("update_running", "An update is already running.", status=409)
    if not _hosted():
        return await asyncio.to_thread(_checkout_apply, space_branch, coworker_branch, reinstall)
    heads = await _heads()
    for key, branch in (("space", space_branch), ("coworker", coworker_branch)):
        if branch not in heads[key]:
            raise ServiceError("unknown_branch", f"{_NAMES[key]} has no branch {branch!r}.", status=422)
    run = _new_run()
    env = {**os.environ, "XO_UPDATE_SPACE_REPO": SPACE_REPO, "XO_UPDATE_COWORK_REPO": COWORKER_REPO,
           "XO_UPDATE_SPACE_DIR": str(SPACE_DIR), "XO_UPDATE_COWORK_DIR": str(COWORKER_DIR)}
    argv = ["bash", str(RUNNER), str(run), space_branch, coworker_branch]
    return _start(run, argv + ["reinstall"] if reinstall else argv, cwd=run.parent, env=env)


def _new_run() -> Path:
    """The folder the next run will make, with older runs pruned."""
    runs = _runs_dir()
    runs.mkdir(parents=True, exist_ok=True)
    _prune(runs)
    return runs / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


def _start(run: Path, argv: list[str], *, cwd: Path, env: dict[str, str]) -> str:
    started = spawn_detached(argv, cwd=cwd, env=env)
    if not started.ok:
        raise ServiceError("update_not_started", f"The update couldn't start: {started.output}", status=500)
    return run.name


def _named_build():
    from services import ui_build

    build = ui_build.named()
    if build is None:
        raise ServiceError("ui_build_unnamed", f"{ui_build.MANIFEST} doesn't name a build of the UI. "
                                               "Restore it with git, then check again.", status=500)
    return build


def interface_due() -> bool:
    """Whether the UI build this Space names isn't installed and can be downloaded."""
    from services import ui_build

    build = ui_build.named()
    return build is not None and build.url is not None and ui_build.installed_version() != build.version


def _checkout_status(space_branch: str, coworker_branch: str) -> dict:
    plan, build = checkout.plan(REPO_ROOT, space_branch), _named_build()
    known = coworker_branch == _UI_BRANCH
    due = known and interface_due()
    return {
        "space": {"branch": space_branch, "latest": plan.latest, "changed_files": len(plan.changed),
                  "update_available": bool(plan.changed), "branches": list(plan.branches)},
        "coworker": {"branch": coworker_branch, "latest": build.commit if known else None,
                     "changed_files": int(due), "update_available": due, "branches": [_UI_BRANCH]},
        "update_available": bool(plan.changed) or due,
        "running": running(),
    }


def _checkout_apply(space_branch: str, coworker_branch: str, reinstall: bool) -> str:
    from services.cowork_agent.runtime_config import native_restart_pid, restart_mode

    if coworker_branch != _UI_BRANCH:
        raise ServiceError("unknown_branch", f"xo-coworker has no branch {coworker_branch!r} here: this install takes "
                                             "the build its xo-space names.", status=422)
    checkout.refuse_unsafe(REPO_ROOT, checkout.plan(REPO_ROOT, space_branch))
    mode, native = restart_mode(), native_restart_pid()
    if mode == "native" and native is None:
        raise ServiceError("runner_changed", "Space's own runner changed while the update started. Try again.",
                           status=409)
    run = _new_run()
    argv = [sys.executable, "-m", "services.coworker.updates.checkout_runner", str(run), "--root", str(REPO_ROOT),
            f"--branch={space_branch}", "--restart", mode, "--server-pid", str(os.getpid()), "--health", _health_url()]
    if mode == "native":
        argv += ["--native-pid", str(native)]
    if reinstall:
        argv.append("--reinstall")
    return _start(run, argv, cwd=REPO_ROOT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def _health_url() -> str:
    """This server's own ``/health``: loopback, unless it listens on one address only."""
    host = os.environ.get("HOST", "").strip()
    if host in ("", "0.0.0.0", "::", "localhost"):
        host = "127.0.0.1"
    return f"http://{f'[{host}]' if ':' in host else host}:{os.environ.get('PORT', '').strip() or '5002'}/health"


def _prune(runs: Path) -> None:
    """Remove all but the newest ``KEEP_RUNS - 1`` runs, making room for the one starting."""
    for old in sorted(p for p in runs.iterdir() if p.is_dir())[: -(KEEP_RUNS - 1)]:
        shutil.rmtree(old, ignore_errors=True)


def latest_run() -> dict | None:
    """The newest run's ``{run_id, phase, message, at}``; None when there
    has been none. ``starting`` until the runner writes its first state; a
    run that stopped mid-way (killed, or the space restarted) is ``failed``."""
    runs = _runs_dir()
    folders = sorted(p for p in runs.iterdir() if p.is_dir()) if runs.is_dir() else []
    if not folders:
        return None
    run = folders[-1]
    try:
        state = json.loads((run / "state.json").read_text())
    except (OSError, ValueError):
        return {"run_id": run.name, "phase": "starting", "message": "Starting the update", "at": None}
    answer = {"run_id": run.name, "phase": state.get("phase"), "message": state.get("message"), "at": state.get("at")}
    if answer["phase"] not in _DONE and not running():
        restarting = state.get("restarting_at")
        if isinstance(restarting, (int, float)) and restarting < _STARTED:
            # Its last step, and this server is the one it started: a supervisor may stop the runner with the old one.
            answer.update(phase="ok", message="Updated")
        else:
            fix = ("Restart the space to go back to the installed version." if _hosted()
                   else f"Run ./install.sh in {REPO_ROOT} to finish it.")
            answer.update(phase="failed", message="The update stopped unexpectedly "
                                                  f"(last step: {answer['message']}). {fix}")
    return answer
