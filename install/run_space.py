"""Starts server.py, for command/supervisor.py.

It has its own name for a reason: the older cowork-api.sh and uninstall.sh stop every process called
"python … server.py" on the machine, and this Space is not theirs to stop.
"""

import runpy
import sys
from pathlib import Path

APP = Path(__file__).resolve().parents[1]

if __name__ == "__main__":
    sys.path[0] = str(APP)                  # as if server.py had been started itself
    sys.argv = [str(APP / "server.py")]
    runpy.run_path(sys.argv[0], run_name="__main__")
