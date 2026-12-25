"""Follows a build on GitHub and its release on Launchpad until the app answers."""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable

from app.services.launchpad.events import Stop, progress
from app.services.launchpad.flow import poll_seconds, timeout
from app.services.launchpad.formats import USER_AGENT
from app.services.launchpad.github_api import GitHub
from app.services.launchpad.launchpad_cli import Launchpad, LaunchpadFailed, _run_workflow

#: A failed release carries this much of what the app itself said.
APP_LOG_LINES = 40
APP_LOG_MAX_CHARS = 8 * 1024
APP_EVENTS = 10
#: How many looks in a row GitHub or Launchpad may miss while a deploy waits on
#: it (about a minute at the usual pace) before the deploy says it is unreachable.
OUTAGE_LOOKS = 20


def probe_url(url: str, seconds: float) -> int | None:
    """The URL's HTTP status; retried while it answers 502-504 or nothing."""
    deadline = time.monotonic() + seconds
    status: int | None = None
    while True:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            status = exc.code
            if status not in (502, 503, 504):
                return status
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            status = None
        if time.monotonic() >= deadline:
            return status
        time.sleep(min(2.0, poll_seconds()))


# ── following a build and a release ──────────────────────────────────────────

class Follow:
    """The build and release waits deploy and watch share."""

    def __init__(self, lp: Launchpad, gh: GitHub | None, full: str | None, branch: str | None,
                 hidden: Iterable[str] = ()) -> None:
        self.lp, self.gh, self.full, self.branch = lp, gh, full, branch
        #: Secrets this deploy set, blanked out of the app's own output: each
        #: line of one (a PEM key), since a log's tail can start inside it.
        self.hidden = sorted({line.strip() for value in hidden for line in value.splitlines()
                              if len(line.strip()) >= 4}, key=len, reverse=True)

    def _hide(self, text: str) -> str:
        for value in self.hidden:
            text = text.replace(value, "••••")
        return text

    @staticmethod
    def _patiently(look: Callable[[], Any]) -> Any:
        """``look()``, again after a pause while GitHub or Launchpad is out of
        reach: a build or release takes minutes, and a short outage says
        nothing about it."""
        for tries_left in reversed(range(OUTAGE_LOOKS)):
            try:
                return look()
            except (LaunchpadFailed, Stop) as exc:
                away = exc.unreachable if isinstance(exc, LaunchpadFailed) else exc.code == "github_unreachable"
                if not away or not tries_left:
                    raise
                if tries_left == OUTAGE_LOOKS - 1:
                    progress(f"{'Launchpad' if isinstance(exc, LaunchpadFailed) else 'GitHub'} did not answer; "
                             "trying again")
            time.sleep(poll_seconds())

    def app_output(self, app_id: str) -> dict[str, Any]:
        """What the app itself said, for a failed release: the last lines of
        its log (the container that crashed when it restarted, else the one
        running) and Launchpad's latest events (rollouts, restarts, probe
        failures). Best effort: not reading them never hides the release's
        own error. Secrets this deploy set are blanked out."""
        found: dict[str, Any] = {"app_log": None, "app_log_previous": None, "events": None}
        for previous in (True, False):
            try:
                got = self.lp.call("app", "logs", app_id, "--tail", str(APP_LOG_LINES),
                                   *(["--previous"] if previous else []))
            except (LaunchpadFailed, Stop):
                continue
            text = got.get("logs") if isinstance(got, dict) else None
            kept = [line for line in (text if isinstance(text, str) else "").splitlines() if line.strip()]
            if kept:
                tail = self._hide("\n".join(kept[-APP_LOG_LINES:]))
                found["app_log"], found["app_log_previous"] = tail[-APP_LOG_MAX_CHARS:], previous
                break
        try:
            got = self.lp.call("app", "events", app_id)
        except (LaunchpadFailed, Stop):
            return found
        items = got.get("events") if isinstance(got, dict) else got
        if isinstance(items, list):
            items = [e for e in items if isinstance(e, dict)]
            when = next((k for k in ("created_at", "timestamp", "time", "last_seen") if items and k in items[0]), None)
            if when:
                items = sorted(items, key=lambda e: str(e.get(when) or ""))
            found["events"] = [{k: self._hide(v)[:300] if isinstance(v, str) else v for k, v in e.items()
                                if v is None or isinstance(v, (str, int, float, bool))}
                               for e in items[-APP_EVENTS:]]
        return found

    def find_run(self, workflow: str | None, sha: str | None) -> dict[str, Any] | None:
        if self.gh is None or not self.full:
            return None
        runs = self.gh.runs(self.full, **({"head_sha": sha} if sha else {"branch": self.branch}))
        exact = [r for r in runs if workflow and _run_workflow(r) == workflow]
        if not exact:
            # The name can be a guess (Launchpad's workflow commit had not
            # arrived): another Launchpad workflow's run is taken only while it
            # is the only one, since two apps can build the same branch.
            others = [r for r in runs if _run_workflow(r).startswith("launchpad-")]
            exact = others if workflow is None or len({_run_workflow(r) for r in others}) == 1 else []
        return max(exact, key=lambda r: int(r.get("id") or 0), default=None)

    def wait_for_run(self, workflow: str | None, sha: str | None) -> dict[str, Any]:
        deadline = time.monotonic() + timeout("build_start_seconds")
        said = False
        while True:
            found = self._patiently(lambda: self.find_run(workflow, sha))
            if found:
                return found
            if time.monotonic() >= deadline:
                raise Stop("build_not_started", f"No GitHub Actions build started for {(sha or '')[:7] or 'the push'}"
                                                f"{' with ' + workflow if workflow else ''}.",
                           fix=f"Check that Actions is enabled for {self.full} and that "
                               f".github/workflows/{workflow or 'launchpad-<slug>.yml'} exists on {self.branch}.")
            if not said:
                progress("Waiting for GitHub Actions to start the build")
                said = True
            time.sleep(poll_seconds())

    def build(self, run_: dict[str, Any]) -> dict[str, Any]:
        """Follow a run to its end; raises Stop unless it succeeds."""
        assert self.gh is not None and self.full
        deadline = time.monotonic() + timeout("build_seconds")
        last = None
        run_id = int(run_["id"])
        while True:
            status, conclusion = run_.get("status"), run_.get("conclusion")
            jobs = (self._patiently(lambda: self.gh.jobs(self.full, run_id))
                    if status in ("in_progress", "completed") else [])
            current = next((s.get("name") for j in jobs for s in (j.get("steps") or [])
                            if s.get("status") == "in_progress"), None)
            key = (status, current)
            if key != last:
                words = {"queued": "Build queued", "waiting": "Build waiting", "requested": "Build requested",
                         "pending": "Build pending", "in_progress": "Building", "completed": "Build finished"}
                progress(words.get(str(status), f"Build {status}") + (f": {current}" if current else ""),
                         run_id=run_id, run_url=run_.get("html_url"), status=status)
                last = key
            if status == "completed":
                if conclusion == "success":
                    return run_
                job = next((j for j in jobs if j.get("conclusion") in ("failure", "timed_out", "cancelled")), None)
                failed = next((s.get("name") for s in ((job or {}).get("steps") or [])
                               if s.get("conclusion") == "failure"), None)
                tail = self.gh.job_log_tail(self.full, int(job["id"])) if job and job.get("id") else None
                raise Stop("build_failed",
                           f"The GitHub Actions build {conclusion or 'failed'}"
                           + (f" at the step “{failed}”." if failed else "."),
                           data={"run_url": run_.get("html_url"), "failed_step": failed, "conclusion": conclusion,
                                 "log_tail": tail})
            if time.monotonic() >= deadline:
                raise Stop("build_timeout", data={"run_url": run_.get("html_url")})
            time.sleep(poll_seconds())
            run_ = self._patiently(lambda: self.gh.run(self.full, run_id)) or run_

    def release(self, app_id: str, *, after: str | None, expect_new: bool) -> dict[str, Any] | None:
        """Wait for the app's release (a new one, past ``after``, when
        ``expect_new``) to be ready. None when there is none and none is coming."""
        deadline = time.monotonic() + timeout("release_seconds")
        last = None
        while True:
            try:
                status = self._patiently(lambda: self.lp.call("app", "status", app_id)) or {}
            except LaunchpadFailed as exc:
                raise exc.stop("release_failed") from None
            app, live, release = status.get("app") or {}, status.get("status") or {}, status.get("release") or {}
            rid = release.get("id")
            if app.get("status") == "stopped":
                raise Stop("release_failed", "The app is stopped on Launchpad.", fix="Start it in Launchpad.")
            replicas: dict[str, Any] = {}
            if expect_new and (rid is None or rid == after):
                note = "Waiting for Launchpad to pick up the new image"
            elif rid is None:
                return None
            else:
                rollout = release.get("rollout_status")
                if rollout == "ready" and app.get("status") == "running":
                    return status
                if rollout in ("failed", "timeout", "stopped"):
                    diagnosis = live.get("diagnosis") or {}
                    why = release.get("failure") or diagnosis.get("message") or release.get("rollout_reason") or rollout
                    data = {"release": release.get("number"), "diagnosis": diagnosis or None,
                            "port": app.get("port"), "exposed_ports": release.get("exposed_ports"),
                            "health_path": app.get("health_path")}
                    kind = diagnosis.get("kind")
                    if kind in ("port", "health_path"):
                        exposed = [p for p in (release.get("exposed_ports") or []) if p != app.get("port")]
                        if kind == "port":
                            fix = (f"The app does not answer on port {app.get('port')}"
                                   + (f" (the image declares {', '.join(map(str, exposed))})" if exposed else "")
                                   + f". Make it listen on 0.0.0.0:{app.get('port')}, or deploy again with the "
                                     "port it really uses.")
                        else:
                            fix = (f"{app.get('health_path')} does not answer"
                                   + (f" (HTTP {diagnosis.get('status_code')})" if diagnosis.get("status_code") else "")
                                   + ". Make it answer, or deploy again with another health path.")
                        raise Stop("health_check_failed", f"Release #{release.get('number')} failed its health "
                                                          f"check: {why}", fix=fix,
                                   data={**data, "kind": kind, **self.app_output(app_id)})
                    raise Stop("release_failed", f"Release #{release.get('number')} failed: {why}",
                               data={**data, **self.app_output(app_id)})
                replicas = live.get("replicas") or {}
                note = f"Release #{release.get('number')}: {rollout or 'starting'}"
                if replicas:
                    note += f" ({replicas.get('available', 0)}/{replicas.get('desired', 1)} ready)"
                if rollout == "superseded":
                    after, expect_new = rid, True
            if note != last:
                progress(note, release=release.get("number"), rollout=release.get("rollout_status"),
                         app_status=app.get("status"), ready=replicas.get("available"),
                         desired=replicas.get("desired"))
                last = note
            if time.monotonic() >= deadline:
                raise Stop("release_timeout", data=self.app_output(app_id))
            time.sleep(poll_seconds("release_poll_seconds"))
