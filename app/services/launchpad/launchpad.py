#!/usr/bin/env python3
"""The XO Launchpad deploy script: the one executor of ``flow.json``.

    launchpad.py check     --project DIR            read files only; print the state as JSON
    launchpad.py preflight --project DIR            ask GitHub and Launchpad what a deploy would meet; change nothing
    launchpad.py deploy    --project DIR [options]  run the flow; JSON progress events, one per line
    launchpad.py watch     --project DIR            follow the latest build and release to the URL
    launchpad.py apps      --project DIR            the Launchpad apps this project could link to
    launchpad.py link      --project DIR --app APP  point deploy.json at an existing app
    launchpad.py unlink    --project DIR [--forget] drop the app from deploy.json (the app keeps running)

``flow.json`` beside this file is the definition: the states, the steps and
their rules, every failure's message and fix, the detection settings and the
Dockerfile templates. This script runs it, and agents read it.

Credentials come from the environment only, set by the Space server: XO_API_KEY
for the Launchpad at XO_LAUNCHPAD_URL and GITHUB_TOKEN, the GitHub connector's token. Neither is
printed, logged, put in an argv or written to disk. Git gets the token through
GIT_CONFIG_* variables (an http extraheader), never in a URL or .git/config;
xo-launchpad gets XO_API_KEY, plus GITHUB_TOKEN for ``app create`` only.
Values the owner types for the app's environment arrive on stdin
(``--secrets-stdin``) and go to xo-launchpad through its environment.

This file is the command line; what it does is in the files beside it, listed
in ``__init__.py``.

Every command runs through ``app.core.commands`` (DEVELOPING.md §7, one executor).
xo-launchpad is the copy installed in this Python's own environment
(``requirements.txt``), never one from PATH.

Events (deploy, watch, apps, link, unlink) are JSON lines on stdout:

    {"type": "step", "step": "build", "title": "...", "status": "running|done|skipped|failed|waiting", "message": "..."}
    {"type": "progress", "step": "build", "message": "...", "data": {...}}
    {"type": "warning", "step": "check", "message": "..."}
    {"type": "status", ...}                                        watch: the app as it is now
    {"type": "result", ...}                                        apps, link, unlink
    {"type": "done", "url": "...", "app": {...}, ...}              last event of a deploy or watch
    {"type": "error", "step": "...", "code": "...", "message": "...", "fix": "..."}
    {"type": "needs", "step": "...", "code": "...", "message": "...", "fix": "...", "options": [...]}

``needs`` stops the flow on a decision only the owner can make (create a repo,
link an app, recreate a deleted app, give the port); deploying again with the
answer carries on. Exit codes: 0 done, 1 error, 3 needs a decision, 130 stopped.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if not __package__:
    # Run as a file: put the xo-space root, the folder that holds app/core/, on
    # the path for the shared modules (app/core/paths/__init__.py can't be asked yet).
    sys.path.insert(0, str(next(p for p in HERE.parents if (p / "app" / "core" / "paths" / "__init__.py").is_file())))

from app.services.launchpad import events  # noqa: E402
from app.services.launchpad import git_commands  # noqa: E402
from app.services.launchpad.app_commands import apps, link, unlink, watch  # noqa: E402
from app.services.launchpad.deploy import Deploy  # noqa: E402
from app.services.launchpad.events import Stop, Stopped, emit  # noqa: E402
from app.services.launchpad.flow import action  # noqa: E402
from app.services.launchpad.formats import ENV_RE  # noqa: E402
from app.services.launchpad.git_commands import GitFailed, _last_line  # noqa: E402
from app.services.launchpad.preflight import preflight  # noqa: E402
from app.services.launchpad.project_check import check  # noqa: E402
from app.utils.passed_on import pass_on  # noqa: E402

from app.services.launchpad.app_commands import _github, _launchpad, _linked  # noqa: E402,F401
from app.services.launchpad.app_links import (
    LINKS_NAME,
    app_missing,
    linked_here,
    _links,
    links_path,
    remember_link,
    vouched_app,
)
from app.services.launchpad.deploy_json import (
    CONFIG_KEYS,
    CONFIG_MAX_BYTES,
    CONFIG_NAME,
    CONFIG_RULES,
    POINTER_KEYS,
    REPO_RULES,
    _branch_ok,
    ordered_config,
    read_config,
    size_name,
    size_names,
    storage_gb,
    storage_ok,
    _text,
    validate_config,
    _whole,
    write_config,
)
from app.services.launchpad.detect import (
    _PLACEHOLDER,
    _PORT_PATTERNS,
    detect_build,
    dockerfile_port,
    env_names,
    has_code,
    _health_in,
    is_sensitive,
    _logical_lines,
    _node_entries,
    _node_plan,
    _node_version,
    _port_in,
    _port_in_command,
    _python_plan,
    _python_version,
    _read_json,
    _read_text,
    render_template,
    repo_name_for,
    slug_name,
)
from app.services.launchpad.events import Step, answer, progress, warn  # noqa: E402,F401
from app.services.launchpad.flow import (
    FLOW_PATH,
    SOURCE_WORDS,
    flow,
    github_api,
    github_fix,
    github_git,
    github_source,
    poll_seconds,
    repo_git_url,
    repo_web_url,
    step_title,
    timeout,
)
from app.services.launchpad.follow import (
    APP_EVENTS,
    APP_LOG_LINES,
    APP_LOG_MAX_CHARS,
    OUTAGE_LOOKS,
    Follow,
    probe_url,
)
from app.services.launchpad.formats import (
    APP_ID_RE,
    DEFAULT_REMOTE,
    FULL_RE,
    HEALTH_RE,
    NAME_RE,
    REMOTE_RE,
    REPO_NAME_RE,
    SHA_RE,
    SLUG_RE,
    USER_AGENT,
    WORKFLOW_RE,
    _WORKFLOW_SLUG,
    workflow_slug,
)
from app.services.launchpad.git_commands import GIT_SAFE, _NEVER_PASS, Git, base_env, push_refusal, run
from app.services.launchpad.github_api import GitHub, ensure_identity, own_repo  # noqa: E402,F401
from app.services.launchpad.launchpad_cli import (
    Launchpad,
    LaunchpadFailed,
    app_ref,
    app_repo,
    app_summary,
    app_url,
    launchpad_sizes,
    launchpad_url,
    _run_workflow,
    size_label,
    workflow_name,
)
from app.services.launchpad.preflight import _preflight_github, _preflight_launchpad  # noqa: E402,F401
from app.services.launchpad.project_check import SUMMARIES, target_words  # noqa: E402,F401
from app.services.launchpad.project_git import (
    _git_dirs,
    _git_remotes,
    github_full,
    own_repos,
    read_git,
    _read_ref,
    remote_head,
    _strip_userinfo,
)

#: Names that are set as well as read. They live in the file that owns them, and reading or setting one here
#: reads or sets it there.
pass_on(__name__, {
    events: ("_current_step",),
    git_commands: ("run_sync",),
})

SCRIPT = Path(__file__).resolve()
SECRETS_MAX_BYTES = 256 * 1024

EXIT_DONE, EXIT_ERROR, EXIT_NEEDS, EXIT_STOPPED = 0, 1, 3, 130


# ── the command line ─────────────────────────────────────────────────────────

def _port(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("must be from 1 to 65535")
    return number


def _disk_gb(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 20:
        raise argparse.ArgumentTypeError("must be from 1 to 20")
    return number


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="launchpad.py", description="Deploy an XO project to Launchpad (flow.json).")
    sub = p.add_subparsers(dest="mode", required=True)
    for mode in ("check", "preflight", "deploy", "watch", "apps", "link", "unlink"):
        command = sub.add_parser(mode)
        command.add_argument("--project", required=True, help="The project folder")
        if mode == "preflight":
            command.add_argument("--name", help="The app name the deploy would use")
        if mode == "deploy":
            command.add_argument("--name", help="The Launchpad app name")
            command.add_argument("--port", type=_port)
            command.add_argument("--health-path", help="An HTTP path; empty for a port check")
            command.add_argument("--create-repo", action="store_true", help="Create a private repo when needed")
            command.add_argument("--repo-name", help="The new repo's name (default: the project folder's)")
            command.add_argument("--recreate", action="store_true", help="Recreate an app deleted on Launchpad")
            command.add_argument("--use-repo", metavar="OWNER/REPO",
                                 help="Confirm deploy.json's repo when it isn't one of the project's remotes")
            command.add_argument("--rebuild", action="store_true", help="Build again with nothing new to push")
            command.add_argument("--allow-app", action="append", default=[], metavar="ID",
                                 help="Push even though it deploys this app outside your account "
                                      "(an id from needs other_apps' data.apps); repeatable")
            command.add_argument("--size", help="A new app's machine size (xo.mini … xo.large, or mini … large)")
            command.add_argument("--storage-path", help="A new app's persistent disk, mounted at this path")
            command.add_argument("--storage-size", type=_disk_gb, help="The disk's size in GB, 1-20 (default 2)")
            command.add_argument("--sensitive", action="append", default=[], metavar="NAME",
                                 help="Mark an environment variable sensitive")
            command.add_argument("--secrets-stdin", action="store_true",
                                 help='Read {"env": {"NAME": "value"}} from stdin')
        if mode == "link":
            command.add_argument("--app", required=True, help="The app's id or exact name")
        if mode == "unlink":
            command.add_argument("--forget", action="store_true", help="Delete deploy.json entirely")
    return p


def read_secrets() -> dict[str, str]:
    raw = sys.stdin.read(SECRETS_MAX_BYTES + 1)
    if len(raw) > SECRETS_MAX_BYTES:
        raise Stop("env_failed", "The environment values are too large.")
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise Stop("env_failed", "The environment values are not valid JSON.") from None
    values = data.get("env", data) if isinstance(data, dict) else None
    if not isinstance(values, dict):
        raise Stop("env_failed", 'Send {"env": {"NAME": "value"}}.')
    out: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not ENV_RE.fullmatch(key):
            raise Stop("env_failed", "Environment variable names are letters, digits and _.")
        if not isinstance(value, str):
            raise Stop("env_failed", f"The value of {key} must be text.")
        out[key] = value
    return out


def _stopped(*_: Any) -> None:
    raise Stopped()


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.mode == "check":
        print(json.dumps(check(args.project), indent=2))
        return EXIT_DONE
    signal.signal(signal.SIGTERM, _stopped)
    try:
        if args.mode == "deploy":
            secrets = read_secrets() if args.secrets_stdin else {}
            Deploy(args, secrets).run()
        else:
            {"preflight": preflight, "watch": watch, "apps": apps, "link": link, "unlink": unlink}[args.mode](args)
        return EXIT_DONE
    except Stop as exc:
        stop = exc
    except GitFailed as exc:
        stop = Stop("internal", f"Git failed: {_last_line(exc.output)}")
    except (Stopped, KeyboardInterrupt):
        stop = Stop("cancelled")
    except Exception as exc:  # noqa: BLE001 - the last line says what failed, never a secret
        stop = Stop("internal")
        stop.message += f" ({exc.__class__.__name__}: {_last_line(str(exc), 200)})"
    emit(stop.kind, step=events._current_step, code=stop.code, message=stop.message, fix=stop.fix,
         action=action(stop.code), data=stop.data or None, options=stop.options)
    return EXIT_STOPPED if stop.code == "cancelled" else EXIT_NEEDS if stop.kind == "needs" else EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
