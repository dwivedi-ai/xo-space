"""A live session's sub-agents: which work now, and the ones its CLI's files show.

Part of ``LiveSession`` (``engine.session``), which holds the state and writes.
"""

from __future__ import annotations

import logging
from typing import Any

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.engine.ports import Writes
from services.cowork_agent.storm.engine.records import StaleEpoch
from services.cowork_agent.storm.runs import records as run_records
from services.cowork_agent.storm.store import StoreFailed

log = logging.getLogger(__name__)


def report_rows(report: c.SupportReport) -> list[dict[str, Any]]:
    return [{"feature": i.feature, "support": i.support, "mechanism": i.mechanism, "enforced_by": i.enforced_by,
             "note": i.note} for i in report.items]


class SessionRuns:
    """The sub-agents of a live session, as stored and as its CLI's files show them."""

    def background_runs(self) -> int:
        """Its live runs that aren't part of the running turn (a foreground
        shell or sub-agent is the turn's own work, and ends with it), as the
        person sees them: an internal run isn't counted. A run known only
        from the runtime's list counts: nothing said it was the turn's."""
        return len(self.facts.runs - self.facts.foreground_runs - self.facts.hidden_runs)

    def runs_counts(self) -> tuple[int, int, int]:
        """(running, waiting, tokens) of its stored sub-agents working now."""
        return self.live_runs.counts(self._waiting_runs())

    def _waiting_runs(self) -> set[str]:
        return {h.run for h in self.facts.held.values() if h.run is not None}

    async def reconcile_runs(self) -> None:
        """Store the runs the CLI's files show that the store doesn't (ch 14
        §2.2), ``source`` disk: one this process says is working is
        ``running`` (``waiting`` while its call is held); one it doesn't has
        ended, as far as anyone can tell (``finished``). Runs left working by
        an earlier process of this session are ``lost``. The files are read
        by the runtime, off the loop."""
        native_id = self.native_id
        if not native_id or self.ended or self.stale:
            return
        try:
            infos = await self.runtime.list_runs(native_id)
        except c.RuntimeFailure as exc:
            log.info("storm: session %s's runs weren't reconciled (%s)", self.meta.id, exc.message)
            return
        states: dict[str, str] = {}

        def prepare() -> None:
            # Read as the write starts: the pump's run events are written one
            # at a time with it, so a run's end can't slip in between.
            waiting = self._waiting_runs()
            states.update({i.run_id: "waiting" if i.run_id in waiting else "running" if i.run_id in self.facts.runs
                           else "finished" for i in infos})

        def write(w: Writes) -> tuple[dict[str, list[str]], list[tuple[str, str]]]:
            lost = run_records.lose(w, now=w.now, session_id=self.meta.id, before_epoch=self.epoch)
            return lost, run_records.found(w, self.meta.ids, infos, epoch=self.epoch, native_id=native_id,
                                           state_of=states.__getitem__)
        try:
            lost, added = await self.write(write, prepare=prepare)
        except (StaleEpoch, StoreFailed) as exc:
            log.info("storm: session %s's runs weren't reconciled (%s)", self.meta.id, exc)
            return
        self.live_runs.live.update(run for run, state in added if state in run_records.LIVE)
        if lost or added:
            self.engine.runs_changed(self)
