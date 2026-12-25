"""The xo-space command. bin/xo-space runs this file on the Python that came with the download."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from command.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
