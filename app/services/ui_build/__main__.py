"""``python -m app.services.ui_build install``: fetch the UI's build that ``install/ui-build.json`` names."""

from __future__ import annotations

import sys


def main(argv: list[str]) -> int:
    if argv != ["install"]:
        print("usage: python -m app.services.ui_build install", file=sys.stderr)
        return 2
    from app.services import ui_build
    from app.services.ui_build.install import install

    named = ui_build.named()
    if named is not None and named.url is None and ui_build.installed_version() != named.version:
        print(f"The UI's build {named.version} has no download yet; skipped. "
              f"{ui_build.DIR_ENV} can point Space at a local build.")
        return 0
    try:
        print(f"The UI is at build {install(named)}.")
    except ui_build.UiBuildError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
