"""What a hosted Space installs when it starts: the agents' own set-up, their CLIs, the shared tools.

``QUIRQ_SKIP_BOOT_INSTALL=1`` turns all of it off (a Space on someone's own
machine). Everything here is non-fatal: what is missing degrades a feature.
"""

from __future__ import annotations

import asyncio
import os
import sys

from app.core.paths import REPO_ROOT
from utils.commands import run_sync


def _boot_installs_disabled() -> bool:
    """Whether the boot-time system-dependency installers are switched off.

    Set QUIRQ_SKIP_BOOT_INSTALL=1 for deployments that must not download or
    install anything beyond requirements.txt: the Docker-free native runner
    does, because it runs on a user's own machine rather than a disposable
    container. Defaults to off, so container and Coder boots are unchanged.

    Callers still work when this is on: both installers are already non-fatal,
    and every dependency they provide degrades a feature rather than breaking
    startup.
    """
    return (os.getenv("QUIRQ_SKIP_BOOT_INSTALL", "") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _run_agent_setup() -> None:
    """Run config/agents/<agent>/setup.sh at boot for each of ``local_agents()``; idempotent and non-fatal."""
    if _boot_installs_disabled():
        print("🔧 QUIRQ_SKIP_BOOT_INSTALL set, skipping agent bootstrap")
        return

    from services.cowork_agent.registry.agent_registry import local_agents, named_agent

    repo_root = str(REPO_ROOT)
    named = named_agent()
    for agent in local_agents():
        script = os.path.join(repo_root, "config", "agents", agent, "setup.sh")
        if os.path.isfile(script):
            _run_setup_script(agent, script, repo_root, owns_env=agent == named)


_required_installs: set[asyncio.Task] = set()


async def _install_template_runtime() -> None:
    """Install the template's runtime (AGENT_NAME) through the lifecycle engine when its CLI is missing, then,
    in the background, the runtimes the Space agent's manifest requires and the rest of the template's list
    (AGENT_NAMES); non-fatal."""
    if _boot_installs_disabled():
        return
    from services.cowork_agent.registry.agent_registry import listed_agents, named_agent, space_agent
    from services.cowork_agent.storm.records.ledger import XO
    from services.runtime_lifecycle import jobs

    named = named_agent()
    try:
        job = await jobs.boot_install(named, by=XO)
    except Exception as exc:  # noqa: BLE001 - a missing CLI degrades its runtime, never the boot
        print(f"⚠️ installing the template's runtime failed (non-fatal): {exc}")
        job = None
    if job is not None:
        print(f"🔧 {job.runtime} install through the lifecycle engine: {job.status}")

    async def required() -> None:
        try:
            for done in await jobs.boot_install_required(space_agent(), by=XO):
                print(f"🔧 {done.runtime} (required by {space_agent()}) install: {done.status}")
        except Exception as exc:  # noqa: BLE001 - a missing CLI degrades its runtime, never the boot
            print(f"⚠️ installing the Space agent's required runtimes failed (non-fatal): {exc}")
        for name in listed_agents():
            if name == named:
                continue
            try:
                done = await jobs.boot_install(name, by=XO)
            except Exception as exc:  # noqa: BLE001 - one runtime failing never stops the next
                print(f"⚠️ installing {name} (listed by the template) failed (non-fatal): {exc}")
                continue
            if done is not None:
                print(f"🔧 {done.runtime} (listed by the template) install: {done.status}")
    task = asyncio.create_task(required())
    _required_installs.add(task)
    task.add_done_callback(_required_installs.discard)


async def _install_default_runtime() -> None:
    """With no agent named and no Space default chosen, install the default runtime when missing; non-fatal."""
    from services.cowork_agent.registry.agent_registry import default_runtime, named_agent, preferred_runtime
    from services.cowork_agent.storm.records.ledger import XO
    from services.runtime_lifecycle import jobs

    if _boot_installs_disabled() or named_agent() or preferred_runtime():
        return
    try:
        job = await jobs.boot_install(default_runtime(), by=XO)
    except Exception as exc:  # noqa: BLE001 - a missing CLI degrades its runtime, never the boot
        print(f"⚠️ installing the default runtime failed (non-fatal): {exc}")
        return
    if job is not None:
        print(f"🔧 {job.runtime} (the default runtime) install: {job.status}")


def _run_setup_script(agent: str, script: str, repo_root: str, *, owns_env: bool) -> None:
    """Run one agent's setup.sh, streaming its output to the server log; only the named agent's may write .env."""
    print(f"🔧 Running agent setup for {agent}...")
    try:
        # 15-minute ceiling covers a cold first-time install (apt + Node + npm
        # + OpenClaw CLI). Steady-state re-runs finish in seconds.
        result = run_sync(["bash", script], cwd=repo_root, timeout=900, inherit_output=True,
                          env={**os.environ, "XO_SETUP_OWNS_ENV": "1" if owns_env else "0"})
        if result.timed_out:
            print(f"⚠️ Agent setup ({agent}) timed out after 15min (non-fatal)")
        elif result.binary_missing or result.exception is not None:
            print(f"⚠️ Agent setup ({agent}) failed (non-fatal): {result.output}")
        elif result.returncode == 0:
            print(f"✅ Agent setup ({agent}) completed")
        else:
            print(f"⚠️ Agent setup ({agent}) exited with code {result.returncode} (non-fatal, server will still start)")
    except Exception as e:
        print(f"⚠️ Agent setup ({agent}) failed (non-fatal): {e}")


def _install_shared_deps() -> None:
    """Install shared, agent-agnostic system deps once at boot.

    Delegates to scripts/install_shared_deps.sh, which ensures rclone
    (gdrive/onedrive connectors), gh (xo-projects-sync backup repos), and
    gnupg (xo-projects-sync encryption) are present. Moving these here means
    workspace templates no longer each have to install them. The script is
    idempotent (skips deps already on PATH) and no-ops on non-apt hosts.
    Non-fatal: a failure logs and returns so the API still comes up.
    """
    if _boot_installs_disabled():
        print("🔧 QUIRQ_SKIP_BOOT_INSTALL set, skipping shared dep install")
        return

    repo_root = str(REPO_ROOT)
    script = os.path.join(repo_root, "scripts", "install_shared_deps.sh")
    if not os.path.isfile(script):
        print(f"⚠️ No shared-deps script (expected at {script}), skipping")
        return

    # Invoke via `bash <script>` (below), which does not require the script's
    # executable bit, so we deliberately do NOT chmod it. chmod-ing on every
    # boot would flip the tracked mode (644 → 755) and surface the file as a
    # spurious git change in the workspace.
    print("🔧 Ensuring shared system deps (rclone, gh, gnupg)...")
    try:
        # 10-minute ceiling covers a cold first-time install (rclone download +
        # gh .deb + apt). Steady-state re-runs finish in seconds.
        #
        # The server is typically launched as venv/bin/python WITHOUT venv
        # activation, so venv/bin is not on PATH, but console scripts pip
        # installs for us live exactly there, next to the
        # interpreter. Prepend it so the script sees them.
        env = os.environ.copy()
        env["PATH"] = os.pathsep.join(
            [os.path.dirname(sys.executable), env.get("PATH", "")])
        result = run_sync(["bash", script], cwd=repo_root, timeout=600, env=env, inherit_output=True)
        if result.timed_out:
            print("⚠️ Shared dep install timed out after 10min (non-fatal)")
        elif result.binary_missing or result.exception is not None:
            print(f"⚠️ Shared dep install failed (non-fatal): {result.output}")
        elif result.returncode == 0:
            print("✅ Shared dep check completed")
        else:
            print(f"⚠️ Shared dep install exited with code {result.returncode} (non-fatal, server will still start)")
    except Exception as e:
        print(f"⚠️ Shared dep install failed (non-fatal): {e}")
