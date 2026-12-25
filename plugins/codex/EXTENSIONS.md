# XO Space inside ChatGPT / Codex

The `quirq` plugin shows your XO Space projects inside the ChatGPT desktop app
(Chat, Work and the Codex tab): in the sidebar, beside a conversation, and
inline when the assistant opens Space. The view is compact and read-only. Space
itself, with chat, setup and every change you make, opens in the browser at
Space's address (default `http://127.0.0.1:5002/`).
It runs on the desktop app only: the plugin's server and Space are local.

## What the user gets

| Surface | How it appears | Backed by |
|---|---|---|
| Sidebar app | **XO Space** in the sidebar | `space_home` (global entrypoint) |
| Conversation panel | **Space projects** tab beside a thread | `space_panel` (thread entrypoint) |
| Inline view | The assistant shows your projects or one project; its answer can carry the inbox or active sessions | `space_open`, `space_open_inbox`, `space_open_sessions`, `space_open_setup` |
| Read tools | The assistant answers from your projects, todos, active sessions and inbox | `space_list_projects`, `space_project_details`, `space_active_sessions`, `space_inbox` |
| @-mentions | Type **@** to attach a project, the inbox or active sessions | `space_mentions` + `xo-space://` resources |
| Chat context | The project you select is shared with the assistant, unless you turn that off | `ui/update-model-context` |
| Settings | Plugin page: fullscreen, context sharing; buttons to check the connection and open Space | `space_settings_read` / `space_settings_update` |
| Onboarding | After install: check/start Space, open it, explain the sidebar and @ | `skills/quirq-onboarding` |

Every way to open Space shows the same view, and every result carries the link
to Space in the browser.

## How it works

- `ui/dashboard.html` is the whole view: one file, no build. It gets its data
  from `space_dashboard` and `space_project_details`, and **Open Space in
  browser** goes through `ui/open-link`.
- `mcp/server.py` only reads from Space, over loopback HTTP: projects, todos,
  active sessions and open inbox items, each cut down to named fields and capped
  at 2 MiB. Redirects are not followed. There is no tool that forwards other
  requests to Space or changes anything in it.
- Settings are stored in `~/.quirq/setup/extension/settings.json` (or
  `$PLUGIN_DATA/settings.json`, or `QUIRQ_EXTENSION_SETTINGS`).

## Package and install

Needs `uv` on the host's PATH to run, and Space running on Linux/macOS/WSL
(default `http://127.0.0.1:5002`).

```powershell
python plugins/codex/scripts/package_plugin.py dist/quirq-extensions-local.zip
```

This writes the upload ZIP (plugin at the archive root). In the desktop app:
**Plugins → New plugin**, select the ZIP, install it, then start a new chat.

Uploading again over an existing upload of the same plugin name can fail with
only "Couldn't add plugin". The desktop app cannot delete uploaded plugins;
delete the old one from its page on chatgpt.com (**Copy link**), or test under a
temporary manifest `name`. Keep only one XO Space installed so the tools are
not duplicated.

`--marketplace` writes a local-marketplace variant instead.

To use another port: set `QUIRQ_EXTENSION_BASE_URL=http://127.0.0.1:<port>`
in the `space` server's `env` in `.mcp.json`. Only loopback HTTP origins with
an explicit port are accepted.

## Validate

The tests live in the repository's `tests/`, not in the plugin, so they never
ship to users:

- `tests/plugins/test_codex_package.py`: the bundle and the upload ZIP. Standard
  library only; runs in every test run.
- `tests/plugins/test_codex_mcp_server.py`: the MCP server. It needs the plugin's
  pinned mcp 1.x, so it skips in a venv with mcp 2.x; run it with:

```powershell
uv run --no-project --with 'mcp==1.28.1' --with 'httpx>=0.28,<1' python -m unittest tests.plugins.test_codex_mcp_server
```

## Known limits

- The view lists projects, todos and active sessions only. Everything else is in
  Space in the browser.
- ChatGPT on the web cannot reach a server on your computer; this is a
  desktop-only, local integration.
