"""Starts XO Space. The program is in ``app/``: ``app/main.py`` builds and serves it.

The hosted image, CI and the scripts start this file, and import ``app`` and a
few more names from it, so it stays here.
"""

if __name__ == "__main__":      # first, so even import-time prints carry their time (uvicorn imports this as ``server``)
    from utils.stamped_output import stamp_lines
    stamp_lines()

from app.main import app, run  # noqa: E402,F401
from app.core.config import _load_storage_roots, _prune_blank_env_shadows, _settings_file  # noqa: E402,F401
from app.lifespan import lifespan  # noqa: E402,F401
from app.routers.agents.gateway import gateway_restart  # noqa: E402,F401
from app.routers.health import health_check  # noqa: E402,F401
from app.workers.hosted_installs import (  # noqa: E402,F401
    _install_default_runtime, _install_template_runtime, _required_installs, _run_agent_setup)

if __name__ == "__main__":
    run()
