"""Records what the server starts and stops, and in which order.

``ORDER_PROBE`` runs the real lifespan in :class:`tests.kits.frozen_sandbox.Sandbox`
with everything it starts replaced by a stand-in that only writes its name
down. It was first run on the ``server.py`` of 7eb119e3, before that file was
split up, and what it printed is ``fixtures/golden/start-stop-order.json``:
the order ``app/lifespan.py`` has to keep. Nothing here names a module of
``app/`` except to make the background jobs that wait for their feature
(``app/workers/registry.py``) find it set up, as every job was started
unconditionally before.
"""

ORDER_PROBE = r"""
import asyncio, contextlib, importlib, io, json, sys, types
from unittest import mock

LOG = []

def note(name, result=None):
    def call(*args, **kwargs):
        LOG.append(name)
        return result
    return call

def anote(name, result=None):
    async def call(*args, **kwargs):
        LOG.append(name)
        return result
    return call

def job(name):
    '''A background job: noted when started, and again when it has been cancelled.'''
    def call(*args, **kwargs):
        LOG.append("start " + name)
        async def forever():
            try:
                await asyncio.Event().wait()
            finally:
                LOG.append("stop " + name)
        return forever()
    return call

def swap(module, attr, value):
    '''Replace ``module.attr``; a dotted ``attr`` reaches into a class or an object.'''
    owner = importlib.import_module(module)
    *path, last = attr.split(".")
    for part in path:
        owner = getattr(owner, part)
    getattr(owner, last)                      # the name must exist
    setattr(owner, last, value)

def swap_bound(attr, value, *modules):
    '''The same for a name the start-up code imported by name: in the first of ``modules`` that there is.'''
    for module in modules:
        try:
            owner = importlib.import_module(module)
        except ModuleNotFoundError:
            continue
        if hasattr(owner, attr):
            setattr(owner, attr, value)
            return
    raise AssertionError(f"{attr} is in none of {modules}")

with contextlib.redirect_stdout(io.StringIO()):
    import server

    SERVICES = "app.services"
    sys.setswitchinterval = note("thread switch time")
    swap_bound("_write_install_pointer", note("install pointer"), "app.lifespan", "server")
    swap("app.core.storage.migrations", "migrate_layout", note("state layout migration"))
    swap("app.services.projects.files.writer_key", "ensure", note("ui writer key"))
    swap_bound("_run_agent_setup", note("agent setup"), "app.workers.hosted_installs", "server")
    swap_bound("_install_template_runtime", anote("template runtime install"), "app.workers.hosted_installs", "server")
    swap_bound("_install_shared_deps", note("shared dependencies"), "app.workers.hosted_installs", "server")
    swap_bound("consume_auth_flow", anote("sign-in from the start link"), "app.workers.sign_in", "server")
    swap("app.integrations.gdrive", "ensure_rclone_running", anote("rclone check"))
    swap("app.services.backup.crypto", "check_gpg_available", note("gnupg check"))
    swap("app.services.skills.installer", "install_xo_skills", note("bundled skills"))
    swap("app.services.skills.catalog", "install_startup_skills", job("startup skills"))
    swap("app.integrations.composio.service", "gateway_reconcile_loop", job("gateway reconcile"))
    swap("app.agents.shared.xo_manifest", "write_static_manifest", anote("xo.json"))
    swap("app.agents.shared.xo_manifest", "seed_agent_status", job("xo.json status"))
    swap("app.services.usage", "run", job("usage"))
    swap("app.services.usage.daily_report", "start_usage_sync_scheduler", job("usage sync"))
    if hasattr(server, "start_usage_sync_scheduler"):
        server.start_usage_sync_scheduler = job("usage sync")
    swap("app.services.activity.migrate", "migrate_runtime_layout", note("tier migration"))
    swap("app.services.issues.sync", "start_github_poller", job("github poller"))
    swap("app.services.connections.sync", "start_connections_poller", job("connections poller"))
    swap("app.services.activity.watcher", "start_watcher", job("watcher"))
    swap("app.services.doctor.log_upkeep", "run", job("storage upkeep"))
    swap("app.services.projects.sharing.sync", "run_relay_poller", job("relay poller"))
    advisory = types.SimpleNamespace(start=note("start advisory"), stop=anote("stop advisory"))
    swap("app.services.limits", "current", lambda: advisory)
    swap("app.services.projects.files.events", "start", note("start file events"))
    swap("app.services.projects.files.events", "stop", anote("stop file events"))
    swap("app.services.projects.files.watch", "watch",
         types.SimpleNamespace(start=note("start file watch"), stop=anote("stop file watch")))
    swap("app.core.loop_watchdog", "start", note("start loop watchdog", object()))
    swap("app.core.loop_watchdog", "stop", anote("stop loop watchdog"))

    # The chat engine: what it is given counts too, so that is noted with it.
    engine = object()
    for module, name in (("worktrees.service", "Worktrees"), ("chats.artifacts", "Made"), ("worktrees.file_versions", "FileVersions"),
                         ("chats.threads.summaries", "Summaries"), ("chats.messages.shared", "LateShares"),
                         ("approvals.integrity_watch", "IntegrityWatch")):
        def start(self, engine, name=name):
            LOG.append("start " + name)
            if name == "FileVersions":
                self.engine = engine
            if name == "Worktrees":
                PARTS["trees"] = self
            if name == "Made":
                PARTS["made"] = self
        swap(f"{SERVICES}.{module}", f"{name}.start", start)
        swap(f"{SERVICES}.{module}", f"{name}.stop", anote("stop " + name))
    PARTS = {}

    async def boot(**given):
        LOG.append("start engine")
        for key, value in given.items():
            several = value if isinstance(value, list) else [value]
            LOG.append(f"  {key}: " + ", ".join(type(v).__name__ for v in several))
        return engine
    swap(f"{SERVICES}.approvals.queue", "boot", boot)
    swap(f"{SERVICES}.approvals.queue", "current", lambda: None)
    swap(f"{SERVICES}.approvals.queue", "shutdown", anote("stop engine"))
    swap(f"{SERVICES}.engine.agent_choice", "load", anote("runtime policy"))
    swap_bound("_install_default_runtime", anote("default runtime install"), "app.workers.hosted_installs", "server")
    swap(f"{SERVICES}.chats.service", "boot", note("start chats"))
    swap(f"{SERVICES}.chats.service", "shutdown", anote("stop chats"))
    swap(f"{SERVICES}.schedules.jobs", "boot", note("start agent jobs"))
    swap(f"{SERVICES}.schedules.jobs", "shutdown", anote("stop agent jobs"))
    swap(f"{SERVICES}.stream", "attach", anote("start stream"))
    swap(f"{SERVICES}.stream", "detach", note("stop stream"))
    swap(f"{SERVICES}.stream", "end_streams_on_exit_signal", note("exit signals taken", note("exit signals given back")))
    swap("app.services.terminal.shells", "registry", types.SimpleNamespace(close_all=anote("stop terminals")))
    swap("app.services.launchpad.runs", "shutdown", anote("stop launchpad runs"))
    swap("app.services.projects.clones", "shutdown", anote("stop clones"))

    # Every job used to start whether its feature was set up or not.
    with contextlib.suppress(ModuleNotFoundError):
        from app.workers import registry
        registry.is_ready = lambda worker: True

    from app.core import background
    registered = []
    keep = background.register
    def register(name, task, **options):
        registered.append([name, {key: value for key, value in options.items() if value}])
        keep(name, task, **options)
    background.register = register

    async def main():
        app = types.SimpleNamespace()
        async with server.lifespan(app):
            await asyncio.sleep(0.05)
            LOG.append("-- serving --")
        await asyncio.sleep(0)
    asyncio.run(main())
at = LOG.index("-- serving --")
print(json.dumps({"start": LOG[:at], "stop": LOG[at + 1:], "registered": registered,
                  "handlers": {"before a worktree goes": len(PARTS["trees"].before_removal),
                               "after a turn": len(PARTS["made"].after_turn)}}))
"""

#: On top of the sandbox's environment: everything that has a switch is on, and a start link is given.
ORDER_ENV = {"QUIRQ_WATCHER_ENABLED": "true", "XO_API_KEY": "", "XO_AUTH_SESSION_ID": "session",
             "XO_POLL_TOKEN": "token", "AGENT_NAME": "claude_code"}
