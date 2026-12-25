"""OpenClaw's channel set-up (the ``channels`` capability): the commands that switch on Slack, Telegram or
Discord once ``POST /api/channels/add`` has saved the tokens.

The manifest's recipe names them: ``config_batch`` (one ``config_set_batch``), then ``post_commands``. The output
of each step lands in the agent's provisioning log. Tokens are always referenced by env-var name in the batch
payload; their values never enter argv.
"""

import asyncio
import json
from datetime import datetime, timezone

from services.cowork_agent.registry.agent_registry import get_active_agent
from utils.commands import run


def start_provisioning(platform: str, recipe: dict) -> bool:
    """Start ``recipe``'s commands in the background; False when it has none."""
    if not recipe.get("config_batch") and not recipe.get("post_commands"):
        return False
    asyncio.create_task(_run_provisioning_bg(platform, recipe))
    return True


async def _run_one(platform: str, argv: list[str]) -> int:
    """Run one CLI argv, append stdout+stderr to the provisioning log,
    and return the exit code (or -1 on a tooling failure).

    The return value is only used to decide whether to continue the chain —
    it is never surfaced to the UI.
    """
    agent = get_active_agent()
    log_path = agent.provisioning_log
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).isoformat()

    result = await run(argv, cwd=str(agent.cwd), timeout=agent.cli_timeout_seconds)
    if result.timed_out:
        _append_log(ts, platform, argv, f"[timed out after {agent.cli_timeout_seconds}s]", rc="timeout")
        return -1
    if result.binary_missing:
        _append_log(ts, platform, argv, f"{agent.binary} CLI not found in PATH", rc="missing-binary")
        return -1
    if result.exception is not None:
        _append_log(ts, platform, argv, result.output, rc="exception")
        return -1

    _append_log(ts, platform, argv, result.output, rc=str(result.returncode))
    return result.returncode


async def _run_provisioning_bg(platform: str, recipe: dict) -> None:
    """Background provisioning chain: batch first, then each post-command.

    Aborts on the first non-zero exit so we don't enable a plugin whose
    config failed to write.
    """
    batch = recipe.get("config_batch") or []
    if batch:
        batch_argv = get_active_agent().command("config_set_batch", batch_json=json.dumps(batch))
        rc = await _run_one(platform, batch_argv)
        if rc != 0:
            _note_chain_aborted(platform, "batch")
            return

    try:
        post_argvs = get_active_agent().render_recipe_commands(recipe.get("post_commands") or [])
    except (KeyError, ValueError) as e:
        _note_chain_aborted(platform, f"invalid post_commands: {e}")
        return

    for argv in post_argvs:
        rc = await _run_one(platform, argv)
        if rc != 0:
            _note_chain_aborted(platform, " ".join(argv))
            return


def _note_chain_aborted(platform: str, where: str) -> None:
    with get_active_agent().provisioning_log.open("a") as log:
        log.write(f"[chain aborted for {platform} at: {where}]\n")


def _append_log(ts: str, platform: str, argv: list[str], output: str, rc: str) -> None:
    """Append one provisioning run to the shared log file. Tokens are never
    in argv (the batch uses `ref: {id: ENV_NAME}`), so logging the full
    argv is safe."""
    with get_active_agent().provisioning_log.open("a") as log:
        log.write(f"\n=== {ts} channel-provisioning: {platform} ===\n")
        log.write(f"$ {' '.join(repr(a) if ' ' in a else a for a in argv)}\n")
        log.write(output)
        if not output.endswith("\n"):
            log.write("\n")
        log.write(f"[exit {rc}]\n")
