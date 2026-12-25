"""What goes into a turn: the text and the images made of the queued wakes, and what the runtime can take."""

from __future__ import annotations

import errno
import json
import mimetypes
import os
import stat
import sys
from dataclasses import replace
from typing import Any, Iterable, Mapping, Sequence

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.engine.model import IMAGE_INPUT_MAX_BYTES
from services.cowork_agent.storm.engine.session import STOPS_RUNS, LiveSession
from services.cowork_agent.storm.runs import records as run_records

_MISSING_ERRNOS = frozenset({errno.ENOENT, errno.EACCES, errno.ENOEXEC, errno.ETXTBSY})


def _runtime_needs(exc: BaseException) -> str | None:
    """The runtime fact a failed start lacked (``installed`` or ``signed_in``); None for any other failure."""
    if isinstance(exc, c.RuntimeFailure):
        return {"cli_missing": "installed", "auth_required": "signed_in"}.get(exc.code)
    if isinstance(exc, OSError) and exc.errno in _MISSING_ERRNOS:
        return "installed"
    return None


def _admit(runtime: c.Runtime, spec: c.SessionSpec, requires: Iterable[str], agent: str) -> c.SupportReport:
    """ch 01 §6's safety rule for a spec about to be stored or opened: the
    runtime's ``check()``, then every feature the preset ``requires`` must be
    enforced by the CLI or the host, never the prompt or nothing. Raises
    ``SpecRefused``."""
    report = runtime.check(spec)
    weak = [f for f in requires
            if (item := report.weakest(f)) is None or item.enforced_by in ("prompt", "none")
            or item.support in ("ignored", "refused")]
    if weak:
        raise c.SpecRefused(f"{agent} can't enforce {', '.join(weak)} for this session, so it would rest on the "
                            "prompt alone; choose another agent.", report)
    return report


def _changed(spec: c.SessionSpec, changes: Mapping[str, Any]) -> c.SessionSpec:
    """``spec`` with an update's model, effort and permission mode."""
    return replace(spec, model=changes.get("model", spec.model), effort=changes.get("effort", spec.effort),
                   permissions=replace(spec.permissions, mode=changes.get("permission_mode", spec.permissions.mode)))


def _runs_an_interrupt_stops(live: LiveSession) -> int:
    """The background runs interrupting the turn would stop as well: none
    where the runtime's interrupt spares them."""
    interrupt = live.features().get("interrupt")
    return live.background_runs() if interrupt is not None and interrupt.behaviour == STOPS_RUNS else 0


def _steers(live: LiveSession) -> bool:
    return steered(live.features())


def steered(features: Mapping[str, c.FeatureSupport]) -> bool:
    """Whether a runtime with these features joins a message sent mid-turn to the running turn."""
    entry = features.get("send_while_running")
    return entry is not None and entry.behaviour == "steered"


def _image_types(live: LiveSession) -> frozenset[str]:
    """The image types the runtime takes as image input (``input.images``)."""
    entry = live.features().get("input.images")
    return frozenset(entry.values) if entry is not None and entry.support in ("native", "emulated") else frozenset()


def _images(metas: list[dict], image_types: frozenset[str]) -> tuple[str, ...]:
    """The wakes' images the runtime can take: its types, still on disk as a
    regular file, within ``IMAGE_INPUT_MAX_BYTES``. One it can't stays a path
    in the envelope; a missing one is never an error that fails the turn."""
    out: list[str] = []
    for path in dict.fromkeys(p for m in metas for p in m.get("images") or ()):
        if mimetypes.guess_type(path)[0] not in image_types:
            continue
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size <= IMAGE_INPUT_MAX_BYTES:
            out.append(path)
    return tuple(out)


#: Heads the background wakes that share a turn with the person's message.
BACKGROUND = ("[Background: news from XO's records that came in with the message above. Answer that message; "
              "use this where it bears on your answer, and raise it only where it changes what the person must "
              "do or decide.]")


def _input(wakes: list[tuple], runs_lost: int = 0, *, image_types: frozenset[str] = frozenset(),
           notes: Sequence[str] = ()) -> c.UserInput:
    """Several queued wakes go into one turn, in order, each its own marked
    block (ch 07 §4.1). The turn is the person's when any of its wakes is;
    then its background wakes (``Wake.background``) follow the rest as
    context, under ``BACKGROUND``. Sub-agents lost since the agent last
    heard (``runs_lost``) are said first (ch 14 §5.3), then the turn's notes
    (``ports.TurnNote``). Images
    the wakes carry go as image input where the runtime takes them
    (``image_types``)."""
    metas = [json.loads(w[2]) for w in wakes]
    origin = "person" if any(m.get("origin") == "person" for m in metas) else \
        "system" if all(m.get("origin") == "system" for m in metas) else "wake"
    contexts = [m["context"] for m in metas if m.get("context")]
    aside = [w for w, m in zip(wakes, metas) if m.get("background")] if origin == "person" else []
    text = _blocks([w for w in wakes if w not in aside])
    if aside:
        text = f"{text}\n\n{BACKGROUND}\n\n{_blocks(aside, 'background ')}"
    if notes:
        text = "\n\n".join((*notes, text))
    if runs_lost:
        text = f"{run_records.untold_note(runs_lost)}\n\n{text}"
    return c.UserInput(text=text, origin=origin, context="\n\n".join(contexts) or None,
                       images=_images(metas, image_types) if image_types else ())


def _blocks(wakes: list[tuple], label: str = "") -> str:
    """Wakes' envelopes, each a marked block; a lone unlabelled one as it is."""
    if len(wakes) == 1 and not label:
        return wakes[0][1] or ""
    return "\n\n".join(f"[{label}{n} of {len(wakes)}: {reason}]\n{envelope or ''}"
                       for n, (_id, envelope, _meta, _created, reason) in enumerate(wakes, 1))


def _new_person_message(wake: tuple) -> bool:
    meta = json.loads(wake[2])
    return wake[0].startswith("msg:") and meta.get("origin") == "person" and not meta.get("handed_back")


def _decision_wait(items: list[str]) -> str:
    return f"waiting for your decision on {', '.join(items)}"


def runtime_package(runtime: c.Runtime) -> str:
    """The package a runtime's class lives in: every module of it logs under
    this name, so its logs are redacted like storm's."""
    module = type(runtime).__module__
    return getattr(sys.modules.get(module), "__package__", None) or module
