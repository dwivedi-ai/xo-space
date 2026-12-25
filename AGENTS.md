# XO Cowork API - Project Instructions

The one instruction file for every coding agent in this repo. `CLAUDE.md` only imports this file, so
edit here.

## Project overview

- FastAPI backend that brokers chat and auth flows.
- Uses the local coding CLIs (the agents under `app/agents/`) for assistant responses.
- Primary API behavior should remain backward compatible.

## Architecture conventions

- `server.py` only starts the program: `app/main.py` builds the app, `app/lifespan.py` holds the start and stop
  order, `app/workers/` one file per background task. A path into the checkout, the state root and the projects
  root come from `app/core/paths/__init__.py`; no other module counts folders upwards (`tests/core/test_paths.py`).
- Keep endpoint handlers in `app/routers/` via `APIRouter`.
- Request and answer forms (Pydantic) live in `app/schemas/`, one file per subject; route files import them.
- Keep business logic in focused clients/services (thin route handlers).
- Preserve request/response contracts unless explicitly asked to change.
- Routes that serve the xo-cowork frontend live under `routers/cowork_agent/`, with shared helpers under `services/cowork_agent/`.
- Placement rule of thumb: only functions specific to running an agent go under `services/cowork_agent/`. Anything a person uses as much as the agent does (the Inbox, connections polling, the swarm client) is a property of the Space and is a top-level package under `services/` (`app/services/inbox/`, `app/services/connections/`, `app/integrations/swarm_api/`, and `app/services/projects/files/`: reading, diffing, saving and undoing a project's files, which an agent engine only reads from). Add-ons that exist only for the xo-coworker UI go in `services/coworker/` (routes under `/api/coworker/` in `routers/cowork_agent/coworker/`), reusing the core's primitives without copying them, so Space's core stays small. Judge by the consumer, not the dependency: connections depend on Composio, which the agent also uses, and still belong at the top level. What those packages share is Space-level too: `app/core/storage/` (the file primitives), `app/utils/timestamps.py`, `app/core/errors.py` (`ServiceError`, the base of every typed service failure), `app/core/periodic.py` (`run_forever`, the shared poll loop), `app/core/git_safe.py` (XO's own git runner: no hooks, fsmonitor or transports) and `app/routers/shared/errors.py` (`http_error`; `ForbidExtra` is in `app/schemas/common.py`). `app/services/connections` never imports the inbox; the inbox registers a new-events listener with it. See DEVELOPING.md section 7.
- Every external command runs through `app/core/commands/` (`run` / `run_spec` over an argv list, `safe_arg`
  for untrusted values). No `shell=True`, no command strings; `tests/utils/test_command_executor.py` enforces
  it and holds the migration backlog.
- Every call to xo-swarm-api goes through `app/integrations/swarm_api/` (one transport in `_http.py`, one module
  per feature). No other module reads `CHAT_API_BASE_URL` or builds a swarm URL;
  `tests/integrations/test_swarm_api.py` enforces it.
- Project sharing (`app/services/projects/sharing/`, internally "the relay") is core, agent-free
  code: `config.py` is its only env reader, `service.py` its only router-facing surface, and per-repo
  bookmarks live under `~/.quirq/sharing/`, never in a project's `.xo/`.

## Agent-modular architecture (read before touching core)

- This is a **broker**: core code never names a specific agent. The active
  backend is resolved from `AGENT_NAME` through one seam, the capability loader
  `app/agents/shared/loader.py` (`load_capability` /
  `try_load_capability`). A capability is a module `adapters/<name>/<cap>.py`; a
  missing module means the router returns its empty/501 shape, while an import
  error inside an existing module fails loudly instead of hiding a broken install.
- **Agent-specific code lives in exactly two trees:**
  `app/agents/<name>/` and `app/agents/<name>/`. Nowhere
  else may name an agent (`openclaw`/`hermes`/`claude_code`), in code or in a
  comment, or hold code that serves one agent only.
- Agents are **auto-discovered** from `app/agents/<name>/manifest.json`
  (`registry/agent_registry.py`), and capabilities from the modules under
  `adapters/<name>/` (`adapters/loader.py`); there is no registry dict. Adding
  an agent = drop those folders, zero core edits.
- The agent a Space starts on with no env configured, or when `AGENT_NAME` names
  an agent that doesn't exist, is the one whose manifest says `"safe_boot": true`
  (OpenCode's), so core names no agent there either.
- Full engineering guide: `DEVELOPING.md`.

## Coding standards

- Prefer clear, maintainable code over clever abstractions.
- Add robust error handling with actionable error messages.
- Use async patterns for network and subprocess operations.
- Avoid logging sensitive values (tokens, secrets, credentials).

## Validation and safety

- The project venv is `venv/bin/python` (system `python3` lacks fastapi).
- After touching core, uphold the modularity invariant (no agent name in core,
  comments included, and nothing there for one agent only; see DEVELOPING.md
  §6): `venv/bin/python -m pytest -q tests/repo/test_modularity.py
  tests/repo/test_agent_only_code.py`.
- Import gate + route parity: `venv/bin/python scripts/check_route_parity.py`
  (must pass). It asserts the invariant (every agent's surface is the shared
  core plus exactly its own `adapters/<name>/routes.py`) instead of a
  hardcoded total, which rots on every route added.
- Validate behavior after edits (lint, compile/tests where feasible).
- Keep changes minimal and targeted; behavior-preserving (no path/request/
  response changes unless explicitly asked).
- Maintain session behavior and existing auth flow semantics.

## Agent behavior preferences

- Start with concise implementation-oriented output.
- Call out assumptions and risks explicitly.
- Prefer production-safe defaults.
- Never approve a pull request, even when asked to; approvals are human (quirq-ai/gate#29: product PRs need one approval). Give review feedback as comments, not "Request changes", and say when a PR is ready for a person's approval.
