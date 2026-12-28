"""Which runtime answers while the wanted one isn't installed.

The wanted runtime is the registry's ``wanted_runtime()``: the Space setting,
``AGENT_NAME``, ``DEFAULT_AGENT`` or the default. While its CLI isn't
installed, the first other runtime (``boot_rank`` order) that is installed,
signed in and allowed by the Space's policy stands in for it. A wanted runtime
that is only signed out keeps its place, and the saved choice is never
changed: installed again, it answers again.

``decide`` is pure. ``refresh`` reads the facts off the event loop and hands
the registry the stand-in, so ``default_runtime()`` itself reads nothing. It
runs at boot and on a policy change (``storm.runtime_policy``), after an action
through XO, when the advisory sees a CLI come or go, and when
GET /api/chat/runtimes is read.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass
from typing import Any, Callable, Collection, Mapping, Sequence

from app.agents.shared.registry.manifests import get_agent, runtimes, set_stand_in, space_agent, wanted_runtime
from app.agents.shared.lifecycle import events, registry

log = logging.getLogger(__name__)

READY, STANDING_IN, SIGNED_OUT, NONE_INSTALLED = "ready", "standing_in", "signed_out", "none_installed"
#: How long one login check may hold a refresh up; it goes on, and a later refresh reads its answer.
LOGIN_WAIT_S = 2.0


@dataclass(frozen=True)
class Seen:
    installed: bool
    signed_in: bool | None = None            # None: not known (not read, or not answered yet)


@dataclass(frozen=True)
class Answer:
    agent: str                               # the runtime that answers when nobody picks one
    wanted: str                              # the one that should; with none installed, the one to install
    state: str
    message: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def decide(order: Sequence[str], wanted: str, seen: Mapping[str, Seen], allowed: Collection[str] | None = None,
           title: Callable[[str], str] = str) -> Answer:
    """Who answers, and one plain sentence when it isn't simply ``wanted``, ready."""
    def permits(name: str) -> bool:
        return allowed is None or name in allowed

    mine = seen.get(wanted, Seen(False))
    if mine.installed:
        if mine.signed_in is False:
            return Answer(wanted, wanted, SIGNED_OUT, f"{title(wanted)} is installed but not signed in. Sign in to it "
                                                      "to start work.")
        return Answer(wanted, wanted, READY)
    others = [n for n in order if n != wanted and permits(n) and seen.get(n, Seen(False)).installed]
    ready = next((n for n in others if seen[n].signed_in), None)
    if ready is not None:
        return Answer(ready, wanted, STANDING_IN, f"{title(wanted)} isn't installed here, so {title(ready)} answers "
                                                  "until it is.")
    if others:
        return Answer(wanted, wanted, SIGNED_OUT,
                      f"{title(wanted)} isn't installed here, and no other installed agent is known to be signed in "
                      f"({', '.join(map(title, others))}). Sign in to one, or install {title(wanted)}.")
    offer = wanted if permits(wanted) else next((n for n in order if permits(n)), wanted)
    which = "No coding agent is" if allowed is None else "None of the coding agents this Space may use is"
    return Answer(wanted, offer, NONE_INSTALLED, f"{which} installed. Install {title(offer)} to start work.")


# ── what is there now ────────────────────────────────────────────────────────

_allowed: tuple[str, ...] | None = None      # the Space policy's list, as last loaded or written
_answer: Answer | None = None
_asked = _applied = 0                        # refreshes started, and the latest one whose answer counts
_logins: dict[str, asyncio.Task] = {}
_listening = False
_unwatch: Callable[[], None] | None = None
_facts: dict[str, tuple[bool, bool]] | None = None
_tasks: set[asyncio.Task] = set()


def allow(allowed: Collection[str] | None) -> None:
    """The runtimes the Space's policy permits (None: every one), from the next refresh on."""
    global _allowed
    _allowed = tuple(allowed) if allowed is not None else None


async def refresh() -> Answer:
    """Read what is installed and signed in, and hand the registry the runtime that answers."""
    global _asked, _applied, _answer
    _asked += 1
    turn, wanted, allowed = _asked, wanted_runtime(), _allowed
    order = [m.name for m in runtimes()]
    there = await asyncio.to_thread(lambda: {n for n in order if _installed(n)})
    asks = [wanted] if wanted in there else [n for n in order if n in there and (allowed is None or n in allowed)]
    logins = dict(zip(asks, await asyncio.gather(*map(_signed_in, asks))))
    if turn < _applied and _answer is not None:
        return _answer                       # one started later has answered already
    _applied = turn
    answer = decide(order, wanted, {n: Seen(n in there, logins.get(n)) for n in order}, allowed, _title)
    before, said, _answer = space_agent(), _answer, answer
    set_stand_in(wanted, answer.agent if answer.state == STANDING_IN else None)
    _log(said, answer)
    if space_agent() != before:
        from app.agents.shared.xo_manifest import write_static_manifest

        await write_static_manifest()
    return answer


def _log(before: Answer | None, now: Answer) -> None:
    if now == before:
        return
    if now.message is not None:
        log.warning("runtimes: %s", now.message)
    elif before is not None:
        log.info("runtimes: %s answers.", _title(now.agent))


def _title(name: str) -> str:
    try:
        return registry.get(name).spec.title
    except Exception:  # noqa: BLE001 - only a name in a sentence
        return name


def _installed(name: str) -> bool:
    try:
        return registry.cli_installed(get_agent(name))
    except Exception:  # noqa: BLE001 - one broken adapter must not hide the others
        log.exception("runtimes: whether %s is installed can't be read", name)
        return False


async def _signed_in(name: str) -> bool | None:
    """The runtime's own login check, off the loop and bounded: some run their CLI. One check per runtime at a time."""
    task = _logins.get(name)
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = _logins[name] = asyncio.create_task(asyncio.to_thread(_login, name))
    done, _ = await asyncio.wait({task}, timeout=LOGIN_WAIT_S)
    return task.result() if done else None


def _login(name: str) -> bool | None:
    try:
        return bool(registry.get(name).spec.logged_in())
    except Exception as exc:  # noqa: BLE001 - unknown, never a broken list
        log.warning("runtimes: %s's login can't be read (%s)", name, type(exc).__name__)
        return None


# ── when to look again ───────────────────────────────────────────────────────

def watch(advisory: Any) -> None:
    """Refresh after every action through XO, and when ``advisory`` sees a CLI installed, removed or signed in."""
    global _listening, _unwatch, _facts
    if not _listening:
        events.on_change(_changed)
        _listening = True
    if _unwatch is not None:
        _unwatch()
    _facts, _unwatch = None, advisory.on_change(_observed)


async def _changed(runtime: str) -> None:
    _logins.pop(runtime, None)               # a check from before the change says nothing about now
    await refresh()


def _observed(snapshot: Any, _accounts: Any) -> None:
    global _facts
    facts = {name: (f.installed, f.signed_in) for name, f in snapshot.runtimes.items()}
    if facts == _facts:
        return
    _facts = facts
    task = asyncio.get_running_loop().create_task(refresh())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def reset() -> None:
    """Forget everything read; for tests."""
    global _allowed, _answer, _facts, _unwatch
    if _unwatch is not None:
        _unwatch()
    _allowed = _answer = _facts = _unwatch = None
    _logins.clear()
    set_stand_in("", None)
