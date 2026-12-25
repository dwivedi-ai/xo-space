"""
Subprocess command-runner utility.

A small wrapper over `asyncio.create_subprocess_exec` (and a sync sibling
over `subprocess.run`) so new code that needs to shell out — to the agent
CLI or anything else — has a single, consistent entry point with:

* timeout enforcement (kills the process instead of hanging forever),
* captured stdout+stderr (merged, so call sites can log one stream),
* optional append-to-log-file for background provisioning flows,
* structured `CommandResult` return type (no bare ints floating around).

Designed to pair with `app.agents.shared.registry.manifests.AgentManifest.command`,
which renders templated argvs from the manifest — those argvs go directly
into `run` / `run_sync` here.

Examples
--------
    # Async (inside a route handler or background task):
    from app.core.commands import run
    from app.agents.shared.registry.manifests import get_active_agent

    agent = get_active_agent()
    argv = agent.command("models_set", model="provider/model-1")
    result = await run(argv, cwd=agent.cwd, timeout=agent.cli_timeout_seconds)
    if not result.ok:
        log.warning("cli failed: %s", result.output)

    # Sync (scripts, startup checks):
    from app.core.commands import run_sync
    result = run_sync(["git", "rev-parse", "HEAD"])
    print(result.output.strip())

    # With a log file (background provisioning style):
    await run(argv, cwd=agent.cwd, log_path=agent.provisioning_log,
              log_label=f"provisioning: {provider_id}")

Security
--------
These helpers ONLY use `create_subprocess_exec` / `subprocess.run` with a
list argv — never `shell=True`. Do not add a `shell=True` path; callers
should pre-render argvs (e.g. via manifest command templates) so user
input never reaches a shell interpreter.
"""

from __future__ import annotations

import asyncio  # noqa: F401
import signal  # noqa: F401

from app.core.commands import command_log
from app.core.commands import running
from app.core.commands import streams
from app.utils.passed_on import pass_on

from app.core.commands.command_log import (
    _AUTH_HEADER_RE,
    COMMAND_LOG_ARCHIVE_DIR,
    _COMMAND_LOG_ENTRY_CAP_CHARS,
    _COMMAND_LOG_LOCK,
    _DEDUPE_HEAD_MAX,
    _DEDUPE_KEYS_MAX,
    _FILE_PREFIX_BYTES,
    _HEAD_LINES,
    _INLINE_SECRET_RE,
    _LAST_OUTPUTS,
    _OUTPUT_UNCHANGED,
    OUTPUT_UNCHANGED_PREFIX,
    _OUTPUT_WITHHELD,
    _REDACTED,
    _SENSITIVE_FLAGS,
    _TOKEN_PREFIX_RE,
    _archive_dir_for,
    archive_path_for,
    _cap_log_output,
    _command_log_status,
    _dedupes_command_log,
    _default_command_log_path,
    _default_command_logging_enabled,
    _emit_logs,
    _flock,
    _is_sensitive_flag,
    _iter_log_paths,
    _keeps_command_log_archive,
    _legacy_command_log_paths,
    log,
    _previous_command_log_path,
    _redact_argv,
    _redact_text,
    _render_log_entry,
    _render_log_parts,
    _render_output,
    _same_file,
    _warn_logging_failed,
    _write_deduped,
    _write_log,
)
from app.core.commands.processes import (
    boot_time,
    _open_members,
    _pidfd_exited,
    process_parent,
    process_start_ticks,
    reap_orphan,
    _session_members,
    signal_and_wait,
    _stat_fields,
    _stat_int,
)
from app.core.commands.results import CommandResult, _text  # noqa: F401
from app.core.commands.running import (
    _drain_stream,
    _kill_tree,
    run_sync,
    run_watched,
    _stop_tree,
    _stop_tree_sync,
    streaming,
    _wait_and_read_files,
)
from app.core.commands.spec import (
    SHELL_OPERATORS,
    CommandSpec,
    CommandSpecError,
    run_spec,
    run_spec_sync,
    safe_arg,
    split_command,
)
from app.core.commands.streams import (
    _LIVE,
    PIPE_CLOSE_GRACE_S,
    STDERR_LINE_KEEP,
    STDERR_QUEUE_LINES,
    STDERR_TAIL_LINES,
    STDOUT_QUEUE_LINES,
    _STREAM_END,
    LineTooLong,
    LiveProcess,
    StreamProcess,
    _StreamProtocol,
    live_processes,
    _signal_group,
    spawn_stream,
)
from app.core.commands.terminal import (
    PTY_MAX_PENDING_INPUT,
    PTY_READ_INTERVAL,
    _PTY_SHIM,
    PtyProcess,
    _set_winsize,
    _signal_all,
    spawn_pty,
    _tty_session_members,
)

#: Names that are set as well as read. They live in the file that owns them, and reading or setting one here
#: reads or sets it there.
pass_on(__name__, {
    command_log: ("_COMMAND_LOG_MAX_BYTES", "_WARNED_COMMAND_LOG_PATHS", "_identity_of"),
    running: ("CANCEL_GRACE_S", "run", "spawn_detached"),
    streams: ("STREAM_LINE_LIMIT",),
})
