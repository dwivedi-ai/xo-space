"""What a deploy asks Launchpad, through its command xo-launchpad, and what the answers mean."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from app.services.launchpad.events import Stop
from app.services.launchpad.flow import flow
from app.services.launchpad.git_commands import base_env, _last_line, run
from app.services.launchpad.project_git import github_full


def app_url(app: dict[str, Any]) -> str | None:
    return app.get("public_url") or app.get("url")


def app_ref(app: dict[str, Any]) -> dict[str, Any]:
    return {k: app.get(k) for k in ("id", "name", "slug")}


def launchpad_url() -> str:
    """The Launchpad this run talks to: XO_LAUNCHPAD_URL from the Space's .env,
    and nothing else. Empty when unset, which stops the run (``_launchpad``):
    xo-launchpad would otherwise use a beta Launchpad of its own choosing."""
    return os.environ.get("XO_LAUNCHPAD_URL", "").strip().rstrip("/")


class LaunchpadFailed(Exception):
    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)

    @property
    def no_launchpad(self) -> bool:
        """The address has no Launchpad routes at all: the web framework's bare
        404 ("Not Found"), not one of Launchpad's own ("app not found", ...)."""
        return self.message.strip() == "HTTP 404: Not Found"

    @property
    def not_found(self) -> bool:
        return not self.no_launchpad and ("HTTP 404" in self.message or "App not found" in self.message)

    @property
    def unreachable(self) -> bool:
        return any(sign in self.message for sign in ("Could not reach Launchpad", "HTTP 502", "HTTP 503", "HTTP 504"))

    def stop(self, code: str = "create_failed") -> Stop:
        text = self.message
        if self.no_launchpad:
            return Stop("launchpad_not_here", f"There is no Launchpad at {launchpad_url()}.")
        if "HTTP 401" in text or "authentication rejected" in text or "Not signed in" in text:
            return Stop("launchpad_key_invalid", f"Launchpad at {launchpad_url()} rejected this Space's XO key.")
        if self.unreachable:
            return Stop("launchpad_unreachable", f"Launchpad could not be reached: {text}")
        if "HTTP 429" in text:
            return Stop("launchpad_limit", f"Launchpad refused: {text}")
        if re.search(r"\bsize\b", text, re.IGNORECASE) and re.search(r"HTTP 4(00|22)", text):
            return Stop("size_not_allowed", f"Launchpad refused the size: {text}")
        if "HTTP 403" in text or "access denied" in text or "HTTP 402" in text:
            return Stop("launchpad_forbidden", f"Launchpad at {launchpad_url()} refused: {text}")
        if ".github/workflows" in text and "404" in text:
            return Stop("github_workflow_scope", data={"launchpad": text})
        return Stop(code, f"{flow()['failures'][code]['message']} Launchpad said: {text}")


class Launchpad:
    def __init__(self, key: str) -> None:
        self.key = key
        self.bin = os.environ.get("XO_LAUNCHPAD_BIN") or str(Path(sys.executable).with_name("xo-launchpad"))

    def available(self) -> bool:
        return os.path.isfile(self.bin) and os.access(self.bin, os.X_OK)

    def call(self, *args: str, extra_env: dict[str, str] | None = None, seconds: float | None = None) -> Any:
        env = {**base_env(), "XO_API_KEY": self.key, "XO_LAUNCHPAD_URL": launchpad_url(), **(extra_env or {})}
        result = run([self.bin, "--json", "--yes", *args], env=env, seconds=seconds, quiet=True)
        if result.binary_missing:
            raise Stop("launchpad_cli_missing")
        if not result.ok:
            message = _last_line(result.stderr or result.output) or f"exit {result.returncode}"
            raise LaunchpadFailed(message.removeprefix("Error: "))
        try:
            return json.loads(result.output) if result.output.strip() else None
        except ValueError:
            raise LaunchpadFailed("xo-launchpad printed something that is not JSON") from None

    def ask(self, *args: str, failing: str = "launchpad_unreachable", **kw: Any) -> dict[str, Any]:
        """``call`` whose failure ends the run, as ``failing`` unless Launchpad's words say more."""
        try:
            return self.call(*args, **kw) or {}
        except LaunchpadFailed as exc:
            raise exc.stop(failing) from None

    def apps(self) -> list[dict[str, Any]]:
        return self.ask("app", "list").get("apps") or []


def size_label(name: str | None) -> str:
    tier = next((s for s in flow()["sizes"]["tiers"] if s["name"] == name), None)
    return f"{name}, {tier['cpu']:g} CPU and {tier['memory_gb']:g} GB memory" if tier else str(name or "the default size")


def launchpad_sizes(template: str = "github") -> dict[str, Any]:
    """The size tiers, for the form. Launchpad doesn't list them, so they are
    flow.json's; it applies the template's default and refuses a size the
    template doesn't take (``size_not_allowed``)."""
    tiers = flow()["sizes"]["tiers"]
    return {"tiers": tiers, "default": None, "allowed": [s["name"] for s in tiers], "template": template,
            "fixed_after_create": True, "source": "flow.json"}


def app_repo(app: dict[str, Any]) -> str | None:
    params = app.get("params") if isinstance(app.get("params"), dict) else {}
    url = params.get("repoUrl")
    return github_full(url if isinstance(url, str) else None)


def app_summary(app: dict[str, Any]) -> dict[str, Any]:
    params = app.get("params") if isinstance(app.get("params"), dict) else {}
    return {"id": app.get("id"), "name": app.get("name"), "slug": app.get("slug"), "source": app.get("source"),
            "status": app.get("status"), "url": app_url(app),
            "repo": app_repo(app), "branch": params.get("branch"), "port": app.get("port")}


def workflow_name(slug: str | None) -> str | None:
    return f"launchpad-{slug}.yml" if slug else None


def _run_workflow(run_: dict[str, Any]) -> str:
    return os.path.basename(str(run_.get("path") or "").split("@", 1)[0])
