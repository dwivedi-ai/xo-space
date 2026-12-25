"""The words of a command that a rule matches, with each flag in one spelling."""

from __future__ import annotations

import re
from typing import Iterable

from services.cowork_agent.storm.review.command_tables import GIT_GLOBAL_VALUED

# ── Words a rule matches ─────────────────────────────────────────────────────

_SHORT_FLAGS = re.compile(r"^-[A-Za-z]+$")
#: Other spellings of the same flag, for the commands whose rules matter most.
FLAG_ALIASES = {
    "rm": {"-R": "-r", "--recursive": "-r", "--force": "-f", "--dir": "-d", "--verbose": "-v",
           "--interactive": "-i"},
    "cp": {"-R": "-r", "--recursive": "-r", "--force": "-f", "--archive": "-a", "--verbose": "-v"},
    "mv": {"--force": "-f", "--verbose": "-v", "--no-clobber": "-n"},
    "chmod": {"--recursive": "-R", "--verbose": "-v"},
    "chown": {"--recursive": "-R", "--verbose": "-v"},
}


def canonical_words(words: Iterable[str]) -> tuple[str, ...]:
    """The form rules compare. The program by name only; git's options
    before its subcommand dropped; and each run of short flags, with their
    long spellings, folded into one sorted word, so ``rm -fr``, ``rm -rf``,
    ``rm -r -f``, ``rm -fR`` and ``rm --recursive --force`` are all
    ``rm -fr`` and ``git -C . push`` is ``git push`` (R-E F6, F7). Rules
    compare a command's flags as sets wherever they stand (``rules.py``)."""
    words = list(words)
    if not words:
        return ()
    program = words[0].rsplit("/", 1)[-1]
    aliases = FLAG_ALIASES.get(program, {})
    out = [program]
    rest = words[1:]
    if program == "git":
        while rest and rest[0].startswith("-"):
            flag = rest.pop(0)
            if flag in GIT_GLOBAL_VALUED and rest:
                rest.pop(0)
    run: set[str] = set()
    for word in rest:
        word = aliases.get(word, word)
        if _SHORT_FLAGS.match(word):
            run.update(aliases.get(f"-{c}", f"-{c}")[1] for c in word[1:])
            continue
        if run:
            out.append("-" + "".join(sorted(run)))
            run = set()
        out.append(word)
    if run:
        out.append("-" + "".join(sorted(run)))
    return tuple(out)


def is_flag_run(word: str) -> bool:
    return bool(_SHORT_FLAGS.match(word))
