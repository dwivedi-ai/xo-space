"""What a finished command leaves behind."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CommandResult:
    """Outcome of one subprocess run.

    `returncode` is -1 when no process ran or its code is unknown (binary not
    found, a local exception). On a timeout it is what `subprocess` reports
    for the kill, e.g. -9, with `timed_out` set. Check `ok` rather than
    testing for 0 directly when you want "finished cleanly".
    """

    argv: list[str]
    returncode: int
    output: str  # stdout (+ stderr merged unless separate_stderr was requested)
    duration_seconds: float
    timed_out: bool = False
    binary_missing: bool = False
    exception: str | None = None
    stderr: str = ""  # populated only when separate_stderr=True

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.binary_missing

    @property
    def stdout(self) -> str:
        """Alias for `output`, so call sites ported from `subprocess.run`
        keep reading `.stdout` / `.stderr` / `.returncode`."""
        return self.output


def _text(value) -> str:
    """bytes or str or None -> str (subprocess hands back bytes when we do
    not ask for text mode, which we cannot when passing binary stdin)."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value)
