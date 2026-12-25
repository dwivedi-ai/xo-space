"""Whether a sed or awk program only prints."""

from __future__ import annotations

import re

from services.cowork_agent.storm.review.command_tables import _flags, _spec

# ── Interpreters and packages ────────────────────────────────────────────────


#: What lets an awk program write a file or run a command: output redirection,
#: pipes, system(), and gawk's @include / @load (the inplace extension rewrites
#: its input files). Matching them anywhere in the program is cruder than
#: parsing it (``$3 > 100`` matches too), and errs towards asking.
_AWK_WRITES = re.compile(r">|\||system|@")
TEXT_PROGRAMS = frozenset({"sed", "awk", "gawk", "mawk", "nawk"})
#: The sed commands that only print or stop, and the s/// flags that only
#: choose what is replaced and printed. Every other command or flag (w, W, e,
#: r, s///w, s///e, …) counts as one that may write or run something.
_SED_PRINT_COMMANDS = frozenset("pPdDqQ=")
_SED_SAFE_FLAGS = frozenset("gpiI0123456789")


def _sed_only_prints(script: str) -> bool:
    """True when every command of ``script`` is an allowlisted one, after
    optional addresses (a line number, ``$``, or ``/regex/``) and ``!``."""
    i, n = 0, len(script)

    def past(delimiter: str, at: int) -> int:
        """The index just past the next unescaped ``delimiter``, or -1."""
        while at < n:
            if script[at] == "\\":
                at += 2
            elif script[at] == delimiter:
                return at + 1
            else:
                at += 1
        return -1

    while i < n:
        if script[i] in " \t\n;":
            i += 1
            continue
        for _ in range(2):                          # an address, or a range of two
            if i >= n:
                return False
            if script[i].isdigit():
                while i < n and script[i].isdigit():
                    i += 1
            elif script[i] == "$":
                i += 1
            elif script[i] == "/":
                if (i := past("/", i + 1)) < 0:
                    return False
            if i < n and script[i] == ",":
                i += 1
                continue
            break
        while i < n and script[i] in " !":
            i += 1
        if i >= n:
            return False
        if script[i] in _SED_PRINT_COMMANDS:
            i += 1
        elif script[i] == "s" and i + 1 < n and script[i + 1] not in "\\\n":
            delimiter = script[i + 1]
            if (i := past(delimiter, i + 2)) < 0 or (i := past(delimiter, i)) < 0:
                return False
            while i < n and script[i] in _SED_SAFE_FLAGS:
                i += 1
        else:
            return False
    return True


_SED_SPEC = _spec("efl", "--expression", "--file", "--line-length", optional="i")
_SED_FLAGS = _flags("efilnErsuz", "--expression", "--file", "--in-place", "--line-length", "--quiet", "--silent",
                    "--regexp-extended", "--separate", "--unbuffered", "--null-data", "--zero-terminated", "--posix",
                    "--sandbox", "--debug", "--follow-symlinks")
_AWK_SPEC = _spec("fvFeilEW", "--file", "--assign", "--field-separator", "--source", "--include", "--load", "--exec")
#: gawk's -d, -p, -o, -D and -L write files or run a debugger: unknown here, so asked.
_AWK_FLAGS = _flags("fvFeilEWbcCgMnNOPrsStV", "--file", "--assign", "--field-separator", "--source", "--include",
                    "--load", "--exec", "--characters-as-bytes", "--traditional", "--copyright", "--gen-pot",
                    "--bignum", "--use-lc-numeric", "--non-decimal-data", "--optimize", "--no-optimize", "--posix",
                    "--re-interval", "--sandbox", "--lint-old", "--version", "--csv")
