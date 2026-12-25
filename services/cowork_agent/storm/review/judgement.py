"""What judging an action gives: its tier, its category, and the reasons, part by part."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum


class Tier(IntEnum):
    ROUTINE = 0
    NOTABLE = 1
    DESTRUCTIVE = 2


# Categories: what default rules can cover. Anything else is "other".
READ_INSIDE = "read_inside"           # reads, searches, listings in the session's folder
GIT_READ = "git_read"                 # read-only git
GIT_LOCAL = "git_local"               # git add, commit, checkout -b in the worktree
EDIT_INSIDE = "edit_inside"           # a file edit, create or delete in the worktree
COMMS = "comms"                       # XO's own comms tools
KNOWN_HOST_GET = "known_host_get"     # a GET to a listed docs or registry host
XO_DOCUMENTED_GET = "xo_documented_get"   # a GET to an XO route the xo-projects skill documents
OTHER = "other"


@dataclass(frozen=True)
class Reason:
    """One reason an action needs a look, at its tier; its path kept apart, so many paths are told once."""

    tier: Tier
    text: str
    path: str | None = None

    def __str__(self) -> str:
        return f"{self.text} ({self.path})" if self.path else self.text


@dataclass(frozen=True)
class Part:
    """One judged piece of an action (a simple command, a file, a URL)."""

    tier: Tier
    category: str
    reasons: tuple[Reason, ...] = ()
    read_only: bool = False
    secret_read: bool = False             # it may read credentials (or XO can't tell what it reads)
    protected: tuple[str, ...] = ()       # protected paths it would write: always denied
    runs_repo_code: bool = False
    unverifiable: bool = False            # it writes where XO can't tell: no grant or rule may cover it
    # What a rule matches against:
    words: tuple[str, ...] = ()           # a command's words, its program by name only
    path: str | None = None               # a file tool's path, relative to the session's folder
    host: str | None = None
    mcp: tuple[str, str] | None = None
    #: Its only secret read is a listing (names and details of XO's state or
    #: a CLI's home, no contents): still asked like one, but not destructive.
    lists_secret: bool = False


@dataclass(frozen=True)
class Assessment:
    parts: tuple[Part, ...]
    refused: str | None = None            # the parser couldn't see through it

    @property
    def tier(self) -> Tier:
        floor = Tier.NOTABLE if self.refused else Tier.ROUTINE
        return max([floor, *(p.tier for p in self.parts)])

    @property
    def reasons(self) -> tuple[Reason, ...]:
        found = [Reason(Tier.NOTABLE, f"XO can't check it: {self.refused}")] if self.refused else []
        for part in self.parts:
            found += [r for r in part.reasons if r not in found]
        return tuple(found)

    @property
    def read_only(self) -> bool:
        return not self.refused and all(p.read_only for p in self.parts)

    @property
    def protected(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(w for p in self.parts for w in p.protected))

    @property
    def unverifiable(self) -> bool:
        return any(p.unverifiable for p in self.parts)


@dataclass
class _Judge:
    """Collects one part's features. Findings only ever add up: once a part
    writes (``wrote``) or uses a flag outside its allowlist (``unknown``),
    nothing later can put it in a default rule's category."""

    tier: Tier = Tier.ROUTINE
    category: str = OTHER
    reasons: list[Reason] = field(default_factory=list)
    read_only: bool = False               # the program only reads, as far as its own words go
    wrote: bool = False                   # something in it writes a file
    secret_read: bool = False
    lists_secret: bool = False            # it lists a private place (see ``Part.lists_secret``)
    protected: list[str] = field(default_factory=list)
    runs_repo_code: bool = False
    unverifiable: bool = False
    unknown_flags: list[str] = field(default_factory=list)
    words: tuple[str, ...] = ()
    host: str | None = None

    def at_least(self, tier: Tier, text: str, path: str | None = None) -> None:
        """Raise the part to ``tier`` for this reason; ``path`` is the one it names, kept out of ``text``."""
        self.tier = max(self.tier, tier)
        reason = Reason(tier, text, path)
        if reason not in self.reasons:
            self.reasons.append(reason)

    def unknown(self, program: str, flag: str) -> None:
        """A flag XO doesn't know: it may write a file or shift which word is
        which (GNU tools also take any unambiguous prefix of a long option,
        ``--out`` for ``--output``), so XO can't check what the command does.
        It asks every time; no grant or rule covers it."""
        self.unknown_flags.append(flag)
        self.unverifiable = True
        self.at_least(Tier.NOTABLE, f"XO doesn't know `{program} {flag}`, so it can't check what it writes")

    def part(self, *, path: str | None = None, mcp: tuple[str, str] | None = None) -> Part:
        category = self.category
        if self.wrote:
            # A write never rides on a read, git or network default rule.
            routine_edit = self.tier == Tier.ROUTINE and not self.protected and category in (OTHER, EDIT_INSIDE)
            category = EDIT_INSIDE if routine_edit else OTHER
        if self.unknown_flags:
            category = OTHER
        # Read-only only as far as XO can tell: an unknown flag may write.
        read_only = self.read_only and not self.wrote and not self.unverifiable
        return Part(self.tier, category, tuple(self.reasons), read_only, self.secret_read or self.lists_secret,
                    tuple(self.protected), self.runs_repo_code, self.unverifiable, self.words, path, self.host, mcp,
                    lists_secret=self.lists_secret and not self.secret_read)
