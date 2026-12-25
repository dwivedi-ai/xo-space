<div align="center">

<a href="https://xo.builders">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="brand/xo-logo.svg">
    <source media="(prefers-color-scheme: light)" srcset="brand/xo-logo-light.svg">
    <img src="brand/xo-logo-light.svg" alt="XO" width="96" height="96">
  </picture>
</a>

# XO Space

**Build, observe and measure agentic work — locally, across every coding agent you use.**

One environment for Claude Code, Codex, OpenCode, Grok Build, Antigravity, OpenClaw and Hermes.<br>
Every project, session, todo and cost on one screen. Measure output, not just tokens.

[Quick start](#quick-start) · [Capabilities](#key-capabilities) · [Supported agents](#supported-agents) · [How it works](#how-it-works) · [Docs](https://docs.quirq.dev) · [Contributing](#contributing)

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.141%2B-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![License](https://img.shields.io/github/license/quirq-ai/xo-space?style=flat-square)](LICENSE)
[![Issues](https://img.shields.io/github/issues/quirq-ai/xo-space?style=flat-square)](https://github.com/quirq-ai/xo-space/issues)
[![Good first issues](https://img.shields.io/github/issues/quirq-ai/xo-space/good%20first%20issue?style=flat-square&label=good%20first%20issues)](https://github.com/quirq-ai/xo-space/labels/good%20first%20issue)

</div>

---

## The problem

Every coding agent keeps its own session store, its own auth, its own todo list and its own idea of what a "project" is. Use two of them on the same codebase and you have two histories, two usage bills and no single place to look. And none of them tell you what was actually *delivered* — only what was spent.

## What XO Space is

XO Space is the **environment layer** between your machine and your agents: a local server (this repository) that sits in front of the agents you already have installed, plus a browser UI that reads what they do. It does not run models or replace the agents. It stitches them together and measures what they deliver.

```bash
curl -fsSL https://quirq.ai/install | sh      # then open http://localhost:5002/
```

---

## Key capabilities

- 👀 **Watch your agents work** — see which agent is active in which project right now, what it touched, and what it's been doing session by session.
- 🗂️ **Your whole workspace in one place** — every folder is a project. Files, git history, todos and live agent activity, browsable from one screen instead of five terminals.
- ✅ **Manage the work, not the chat** — todos per project, kept up to date as agents check them off, so you always know what's done and what's next.
- 🔌 **One API for every agent** — `POST /api/chat/prompt`, read an SSE stream. every runtime chats on storm, XO's session engine; name the `agent` in the request, or set the default with one environment variable. OpenClaw and Hermes chat through their own gateway instead.
- 📡 **Sessions across runtimes** — session telemetry from every agent that exposes it, side by side, whichever one you're chatting with.
- 📈 **Know what it cost** — tokens, cost, per-model and per-tool breakdowns in one shape regardless of runtime.
- 🛰️ **Local-first** — binds to `localhost`, needs no account, sends nothing until you sign in. [What leaves your machine](#what-leaves-your-machine).

---

## Quick start

### Install in Codex

Add this repository to Codex once:

```bash
codex plugin marketplace add quirq-ai/xo-space
```

Open **Plugins → Quirq → XO Space → Install**, start a new task, and say
**“Open XO Space.”** Codex installs and starts Space in `~/xo-workspace` (or the
workspace you name), selects the Codex backend, and opens the UI. Existing
installations keep their settings. The server runs while its task/terminal stays
alive. [Plugin setup, prerequisites and development-branch installs](plugins/quirq/README.md).

### One-click setup

Run this from the directory you want as your workspace — each sub-folder becomes a project:

```bash
curl -fsSL https://quirq.ai/install | sh
```

Then open **http://localhost:5002/**.

What the installer does: clones this repo into `./xo-space`, creates a Python 3.12 venv with [uv](https://docs.astral.sh/uv/), and starts the server in the foreground. Ctrl-C stops it; re-running the command updates and restarts it. Machine-local state and logs live in `./.quirq/`, next to your projects — including `logs/quirq.log` for server output and `inbox/activity/commands.log` for every external command Quirq runs in that state root — and the whole install is one folder you can move or delete. For a clean removal that keeps your project folders, run `./xo-space/uninstall.sh` — see [INSTALLATION.md](INSTALLATION.md#uninstalling).

**Requirements:** `git`. Everything else is optional and only disables its own feature — `node`/`npm` for installing an agent CLI, `gh` for project backup, `rclone` for Drive/OneDrive. Windows runs under WSL ([details](INSTALLATION.md#windows)).

### Manual setup

Same result, step by step — if you'd rather see what you're running, or you're going to hack on it:

```bash
# 1. Clone
git clone https://github.com/quirq-ai/xo-space && cd xo-space

# 2. First run — detects the checkout, uses it in place, writes ./.env with
#    working defaults, and starts the server. Ctrl-C when you've seen it.
./install.sh

# 3. Configure — edit .env to taste (see the table below), then run again
./install.sh
```

`.env` is written once and never rewritten, so your edits survive updates. Values exported in your shell win over the file (`PORT=8080 ./install.sh`). The keys it contains:

| Key | What it does | Default |
|---|---|---|
| `AGENT_NAME` | The Space's agent: `claude_code`, `codex`, `opencode`, `grok_build`, `antigravity`, `openclaw`, `hermes`. A name Space doesn't have logs a warning and Space starts on the default, `opencode` | `claude_code` |
| `XO_PROJECTS_ROOT` | Your workspace — the directory whose sub-folders are projects | the directory you ran the installer from |
| `QUIRQ_STATE_ROOT` | Machine-local state: runtime config, saved credentials, watcher cursors, logs. Must not be inside a project | `./.quirq` in that directory |
| `AI_WORKSPACE_ROOT` | Shown as the AI workspace path in the runtime configuration report; nothing is started there | same as `XO_PROJECTS_ROOT` |
| `HOST`, `PORT` | Where the server listens. Loopback only by default. The API has no login, so `HOST=0.0.0.0` lets every device on your network read and change your files: use it only on a network you trust | `127.0.0.1`, `5002` |
| `ALLOWED_ORIGINS` | Other addresses you open Space under, comma-separated, such as `http://space.example.com:5002`. Over plain http Space answers only under names it knows. Not needed for `localhost`, an IP address, an https proxy, a name without a dot (`mybox`) or one ending in `.local`, `.internal` or `.home.arpa`; under `.lan`, `.home`, `.corp`, `.intranet`, `.private` and `.ts.net` it is needed to save anything | unset |
| `STAGE` | `local` finds agent CLIs with `which`; `beta` assumes the hosted container layout | `local` |
| `QUIRQ_WATCHER_SOURCE_MODE` | `all` — the watcher reads every installed agent's session store, so Sessions shows all of them; `active` — only `AGENT_NAME`'s | `all` |
| `QUIRQ_SKIP_BOOT_INSTALL` | `1` — install nothing beyond `requirements.txt`. Set `0` to let boot hooks `apt`/`nvm`/`npm -g` the agent CLI for you | `1` |
| `UVICORN_RELOAD` | Auto-restart on code changes — turn on when hacking on the server | `false` |
| `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` | Optional. The agent CLI normally uses its own login; set one only if it isn't already authenticated. Leave commented rather than blank | unset |
| `XO_API_KEY` | Links this install to your XO account | unset |

Agent-specific knobs (`CLAUDE_CLI_PATH`, `CODEX_CLI_PATH`, the OpenClaw/Hermes gateway URLs and tokens, Google Drive/Vercel connector settings) are documented in [`.env.example`](.env.example). Roots, the state directory and watcher timing: [INSTALLATION.md](INSTALLATION.md#configuration).

**First run.** Open `http://localhost:5002/`. Home shows what is worth your time across every project; each folder in your workspace is a project. Before the first chat, check Settings: the workspace paths are the ones you meant, and the agent you want to use is connected. Full walkthrough: [INSTALLATION.md](INSTALLATION.md).

**The UI.** The pages come from [xo-coworker](https://github.com/sharmasuraj0123/xo-coworker), a separate repository, and Space serves its built files at `/`. [`install/ui-build.json`](install/ui-build.json) names the exact build this version of Space goes with. To use a build of your own, set `XO_UI_DIR` to the folder that holds xo-coworker's `dist/`; until `install/ui-build.json` names a download, that is the way to get the UI. Old `/space/` links open `/`.

### XO Managed Cloud

Don't want to run a server? [app.xo.builders](https://app.xo.builders/) gives you the same XO Space, already running, in an XO-provisioned workspace — one click, nothing to install, your agents and projects ready when you open the tab.

| | Self-hosted | XO Managed Cloud |
|---|:---:|:---:|
| Runs on | your machine | XO-provisioned workspace |
| Setup | one command, you keep it running | none — always on |
| Account & sign-in | optional | built in |
| Updates | re-run the installer | automatic |
| Sharing projects with a team | via GitHub backup | built in |
| Code | this repo | this repo |

---

## Supported agents

Pick the active agent with `AGENT_NAME` (or in Settings). Agents that expose session telemetry show up in Usage even when they are not the active one.

| Agent | `AGENT_NAME` | Chat | Sessions | Notes |
|---|:---:|:---:|:---:|---|
| **Claude Code** | `claude_code` | ✅ | ✅ | `claude` CLI subprocess; what `install.sh` sets |
| **Codex** | `codex` | ✅ | ✅ | `codex exec` subprocess |
| **OpenCode** | `opencode` | ✅ | ✅ | `opencode` CLI; the default when `AGENT_NAME` is unset. Works without signing in, on its free models |
| **OpenClaw** | `openclaw` | its own gateway | ✅ | Gateway on `:18789`. Space sets it up, restarts it and shows its status and past conversations; you chat with it through its own gateway and channels |
| **Hermes** | `hermes` | its own gateway | ✅ | Gateway on `:8642`, one per profile. Same as OpenClaw, with its own dashboard |
| **Antigravity** | `antigravity` | ✅ | ✅ | `agy` CLI subprocess + Google OAuth |
| **Grok Build** | `grok_build` | ✅ | ✅ | `grok` CLI subprocess |
| **Your own** | `<name>` | ✅ | ✅ | Drop `config/agents/<name>/` + `services/cowork_agent/adapters/<name>/` — auto-discovered, no core edits. Guide: [DEVELOPING.md §4](DEVELOPING.md) |

---

## How it works

```
   Space UI (/)  ·  XO desktop app  ·  any HTTP/SSE client
                                 │
                                 ▼
                 ┌───────────────────────────────┐
                 │   xo-space server (this repo)  │
                 │   /api/chat  /api/sessions     │
                 │   /api/files /api/usage  …     │
                 │                                │
                 │   adapters/<agent>/  ← one per │
                 │   agent, loaded by AGENT_NAME  │
                 └───────────────┬───────────────┘
                                 ▼
          ~/.claude/  ~/.codex/  ~/.openclaw/  ~/.hermes/  …
                 (each agent's own on-disk state)
```

**A chat turn on storm** (every agent but OpenClaw and Hermes):

```bash
# 1. Send the prompt — returns at once; the engine runs the turn
curl -sX POST http://localhost:5002/api/chat/prompt \
  -H 'Content-Type: application/json' \
  -d '{"text":"Refactor the auth flow", "client_id":"9b1c..."}'
# → {"session_id":"cse_4f2a...", "turn_id":null}

# 2. Read the session's events as server-sent events
curl -N http://localhost:5002/api/chat/sessions/cse_4f2a.../stream
```

Send the next message with `"session_id"`; `POST /api/chat/abort {"session_id": …}`
stops the turn. **An agent without a runtime** (OpenClaw, Hermes) doesn't chat through Space: a
prompt for it answers `501` (`unsupported`). Use its own gateway.

The router never knows which agent it is talking to. Each agent lives in `services/cowork_agent/adapters/<name>/` behind one interface ([the runtime contract](services/cowork_agent/adapters/contract.py)), and a background watcher tails each agent's on-disk session files to build the workspace views. Architecture in depth: [DEVELOPING.md](DEVELOPING.md). Full API reference: `/docs` on a running server.

**Projects.** Every direct sub-folder of your workspace root is a project. Its `.xo/` folder holds project configuration and todos. The watcher keeps the timeline and session metadata under `~/.quirq/projects/`; the telemetry service keeps usage in `~/.quirq/usage/telemetry.db`. Chat content stays in the agent's own store and is never copied into the project folder.

---

## What leaves your machine

Nothing, by default. A self-hosted install binds to loopback, needs no account, and sends no usage data. Session traces and telemetry stay in `.quirq/` and the agents' own stores.

If you set `XO_API_KEY` (or sign in from the app) to link the install to your XO account, a **daily usage summary** is sent: token counts, estimated cost, and message/session/tool-call counts per model. Normal metric fields exclude prompts, responses and file contents; diagnostic error notes can include source filenames and raw error details. Leave the key unset to stay signed out.

To see what your install decided: read the server's log, `<state root>/logs/quirq.log`: `grep usage_sync ~/.quirq/logs/quirq.log` (or `./.quirq/logs/quirq.log` for an install made with the installer) shows whether usage was sent or skipped, and why. Every external command Quirq runs is recorded in `<state root>/inbox/activity/commands.log`. The installer prints the log pointers on every run.

If `XO_API_KEY` is set **and** `XO_SPACE_ID` names this workspace, project sharing is active: once a minute XO Space asks xo-swarm-api which repos are shared with this workspace, and after you push a shared repo it reports the new commit hashes and your workspace id. Hashes only, never diffs, messages or file contents. Without both values set, the relay makes no network calls at all. In the other direction, a repo someone shares with your workspace is cloned into your XO root automatically (one at a time, never over an existing folder, nothing from it is run); set `PROJECT_SHARING_AUTO_CLONE=false` to keep the clone step manual.

Saved jobs (scheduled or manual) run locally with the server’s environment. Their definitions and results stay under `<quirq state>/scheduler/`, and their per-command output logs under `<quirq state>/logs/scheduler/`. The executor also writes its shared `<quirq state>/inbox/activity/commands.log` unless disabled. Known forms of keys and passwords are taken out, but what your own command prints is kept in both logs, so don't let a job print a secret. At 5 MB the shared log moves to `<quirq state>/inbox/activity/archive/commands.<stamp>.log` (the first start after an update moves an earlier release's `logs/commands.log` there too) and nothing deletes it, so that history grows until you remove it. Set `QUIRQ_COMMAND_LOG_ARCHIVE=false` to keep only the previous log instead, as `<quirq state>/inbox/activity/commands.log.1`, so the log never takes more than about 10 MB. Jobs add no reporting. A command you choose can make its own network requests.

Everything else on the network happens because you asked for it: GitHub when Settings checks for updates, GitHub when you back a project up, connectors you connect, and whatever the agent runtimes themselves do.

---

## Documentation

| Where | What |
|---|---|
| [Space documentation](https://docs.quirq.dev/docs/space) | Full guides: [installation](https://docs.quirq.dev/docs/space/install-space), [UI walkthrough](https://docs.quirq.dev/docs/space/space-walk), [Observability](https://docs.quirq.dev/docs/space/observability) |
| [INSTALLATION.md](INSTALLATION.md) | Prerequisites, first run, local data layout, configuration, Windows |
| [DEVELOPING.md](DEVELOPING.md) | Architecture, adding an agent, validation |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Dev setup, ground rules, PR process |
| **`/docs`** on a running server | API reference (changes with the active agent) |
| [xo-coworker](https://github.com/sharmasuraj0123/xo-coworker) | The browser UI's source |
| [plugins/quirq/README.md](plugins/quirq/README.md) | Codex plugin: click install and open Space |
| [plugin/README.md](plugin/README.md) | Claude Code plugin |
| [AGENTS.md](AGENTS.md) | Rules for AI agents editing this repo |

---

## FAQ

<details>
<summary><b>Does it replace my coding agent?</b></summary>

No. It drives the agents you already have installed and reads what they leave on disk. You still need the agent's own CLI and account.

</details>

<details>
<summary><b>Does it see my conversations?</b></summary>

It reads them from the agent's store to show you sessions, but never copies them into a project folder and never uploads them. See <a href="#what-leaves-your-machine">What leaves your machine</a>.

</details>

<details>
<summary><b>Does it run on Windows?</b></summary>

Under WSL. The watcher uses <code>fcntl</code> and the scripts are bash. See the <a href="INSTALLATION.md#windows">Windows notes</a>.

</details>

<details>
<summary><b>What is quirq?</b></summary>

The output meter — a unit of verified, owner-valued, delivered work, measured by comparing world state before and after instead of trusting self-reports. The <code>.quirq/</code> directory is its local state. <a href="https://docs.quirq.dev/docs/quirq">Read more</a>.

</details>

<details>
<summary><b>Do I need an account?</b></summary>

Not to self-host — everything local works signed out. An account is what connects you to <a href="https://app.xo.builders/">XO Managed Cloud</a>, or links a self-hosted install to it.

</details>

---

## Support

Need help? [Open an issue](https://github.com/quirq-ai/xo-space/issues) — bugs, questions and ideas all go there; say if you're not sure it's a bug. The [Space documentation](https://docs.quirq.dev/docs/space) contains the full guides. For security issues, don't post details — open an issue titled *"Security: request for a private channel"* and a maintainer will reply.

---

## Contributing

We'd love your help. Found a bug 🐛, want a runtime that isn't here 🧩, or have an idea ✨?

- **Start with** [`good first issue`](https://github.com/quirq-ai/xo-space/labels/good%20first%20issue) or [`help wanted`](https://github.com/quirq-ai/xo-space/labels/help%20wanted).
- **Small fix?** Just open the PR. **Bigger change?** Open an issue first so nobody duplicates the work.
- **Adding an agent** is designed to be two folders and zero core edits — the best-paved path in the repo.
- Branch from and target **`main`**; that is what the installer ships. `development` is the maintainers' staging branch, not a PR target.

[CONTRIBUTING.md](CONTRIBUTING.md) has the dev setup, the ground rules and the PR checklist. No CLA — contributions are MIT like the rest of the code.

<div align="center">

<a href="https://github.com/quirq-ai/xo-space/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=quirq-ai/xo-space&max=100" alt="Contributors" />
</a>

</div>

---

## License

Released under the [MIT License](LICENSE).

---

<div align="center">

Part of <a href="https://xo.builders">XO</a> · Maintained at <a href="https://github.com/quirq-ai/xo-space">quirq-ai/xo-space</a> · <a href="https://docs.quirq.dev">Docs</a>

</div>
