"""The shared log of every command: secrets taken out, repeated output written once, full files set aside."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

from app.core.commands.results import CommandResult
from app.core.environment import inbox_activity_dir, logs_dir, quirq_state_dir

log = logging.getLogger("app.core.commands")

_COMMAND_LOG_MAX_BYTES = 5 * 1024 * 1024
_COMMAND_LOG_ENTRY_CAP_CHARS = 4096
#: With QUIRQ_COMMAND_LOG_ARCHIVE=true (the default) every full generation of
#: the shared log is kept here, one file per rotation, and nothing deletes
#: them: disk use grows with how much the server runs. With false, only the
#: previous generation is kept, as ``commands.log.1`` beside the log.
COMMAND_LOG_ARCHIVE_DIR = "archive"
_REDACTED = "[REDACTED]"
_OUTPUT_WITHHELD = "[output not logged]\n"
#: The shared log writes a command's output once per file while it doesn't
#: change: a later entry of the same command (same label, command line and
#: folder) that exited 0 with the very same output (after redaction and the
#: cap, so byte for byte what the entry would hold) carries this line
#: instead, naming the output by its SHA-256 and size, and its own byte
#: offset in the file (so a copy of the line inside some command's output,
#: a `tail` of this log, is never taken for one). The output is the one
#: after an entry above it in the same file with the same command and that
#: digest; ``scripts/expand_command_log.py`` puts every one back, byte for
#: byte. Each file holds every output it refers to, so an archived file
#: stands alone. A failed command always writes its output.
#: QUIRQ_COMMAND_LOG_DEDUPE=off writes every output in full, as before.
OUTPUT_UNCHANGED_PREFIX = "[output unchanged: as this command's entry above; sha256:"
_OUTPUT_UNCHANGED = OUTPUT_UNCHANGED_PREFIX + "{digest}, {size} bytes; at {offset}]\n"
#: A header the expander can read back: its five lines each on one line
#: (a newline inside an argument, the folder or the label is written as it
#: is, so such an entry always carries its output), and not longer than
#: the expander looks back for it.
_HEAD_LINES = 5
_DEDUPE_HEAD_MAX = 60_000
#: The file's first bytes, kept with its inode and size: a new file that
#: reuses a freed inode, or a file truncated and grown again, starts with
#: another entry.
_FILE_PREFIX_BYTES = 128
#: Commands remembered per log file; past this the oldest is forgotten (its
#: next run writes its output in full again).
_DEDUPE_KEYS_MAX = 4096
# log path -> (the file the memory is about: its inode, its size after this
# process's last write and its first bytes, key -> digest of the output
# written last for that key). Another file (``_same_file``) forgets
# everything: the file written must hold every output it refers to.
_LAST_OUTPUTS: dict[str, tuple[tuple[int, int, bytes] | None, "OrderedDict[str, str]"]] = {}
_SENSITIVE_FLAGS = frozenset({
    "--access-token",
    "--api-key",
    "--auth-token",
    "--code",
    "--password",
    "--secret",
    "--token",
})
_AUTH_HEADER_RE = re.compile(r"(?i)(authorization:\s*(?:basic|bearer|token)\s+)(\S+)")
_INLINE_SECRET_RE = re.compile(
    r"(?i)(--(?:access-token|api-key|auth-token|code|password|secret|token)\b\s*[=:]\s*)(\S+)"
)
_TOKEN_PREFIX_RE = re.compile(
    r"\b(?:ghp_[A-Za-z0-9_]+|gho_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]+|ak_[A-Za-z0-9_-]+)\b"
)
_URL_PASSWORD_RE = re.compile(r"""(://[^\s/:@"'<>\\]+:)[^\s/@"'<>\\]+(?=@)""")  # https://name:password@host
# One lock for everything the log writer touches: the size check, the
# rotation rename and the append happen as one step, so two threads finishing
# commands together (scheduler jobs, a request shelling out) cannot both
# rotate the same file. It is held for one small append, never while a
# process runs. The warned set makes "unwritable log" a one-line warning per
# destination; writes are always retried, so a transient failure costs one
# entry rather than the rest of the record.
_COMMAND_LOG_LOCK = threading.Lock()
_WARNED_COMMAND_LOG_PATHS: set[str] = set()


def _redact_text(text: str) -> str:
    redacted = _AUTH_HEADER_RE.sub(rf"\1{_REDACTED}", text)
    redacted = _INLINE_SECRET_RE.sub(rf"\1{_REDACTED}", redacted)
    redacted = _URL_PASSWORD_RE.sub(rf"\1{_REDACTED}", redacted)
    return _TOKEN_PREFIX_RE.sub(_REDACTED, redacted)


def _is_sensitive_flag(token: str) -> bool:
    name = token.split("=", 1)[0].lower()
    return name in _SENSITIVE_FLAGS


def _redact_argv(argv: Sequence[str]) -> list[str]:
    redacted: list[str] = []
    redact_next = False
    for token in argv:
        token = str(token)
        if redact_next:
            redacted.append(_REDACTED)
            redact_next = False
            continue
        if _is_sensitive_flag(token):
            if "=" in token:
                redacted.append(_redact_text(token))
            else:
                redacted.append(token)
                redact_next = True
            continue
        redacted.append(_redact_text(token))
    return redacted


def _cap_log_output(text: str) -> str:
    if len(text) <= _COMMAND_LOG_ENTRY_CAP_CHARS:
        return text
    marker = f"\n...[truncated {len(text) - _COMMAND_LOG_ENTRY_CAP_CHARS} chars]...\n"
    if len(marker) >= _COMMAND_LOG_ENTRY_CAP_CHARS:
        return marker[:_COMMAND_LOG_ENTRY_CAP_CHARS]
    keep = _COMMAND_LOG_ENTRY_CAP_CHARS - len(marker)
    head = keep // 2
    tail = keep - head
    return text[:head] + marker + text[-tail:]


def _render_output(result: CommandResult, *, cap: bool = True) -> str:
    if result.stderr:
        combined = f"{result.output}[stderr]\n{result.stderr}" if result.output else f"[stderr]\n{result.stderr}"
    else:
        combined = result.output
    redacted = _redact_text(combined)
    return _cap_log_output(redacted) if cap else redacted


def _command_log_status(result: CommandResult) -> str:
    return (
        "timeout" if result.timed_out
        else "missing-binary" if result.binary_missing
        else "exception" if result.exception is not None
        else str(result.returncode)
    )


def _default_command_logging_enabled() -> bool:
    return ((os.getenv("QUIRQ_COMMAND_LOG", "") or "").strip().lower() != "off")


def _default_command_log_path() -> Path | None:
    if not _default_command_logging_enabled():
        return None
    override = (os.getenv("QUIRQ_COMMAND_LOG_PATH", "") or "").strip()
    if override:
        return Path(override).expanduser()
    # Earlier releases kept commands.log at the top of the state root, then in
    # logs/. Keep appending to an old copy until the server's boot migration
    # moves it, so a command run before that, or by an older server sharing
    # the root, never splits the log in two.
    new = inbox_activity_dir() / "commands.log"
    if not new.exists():
        for old in _legacy_command_log_paths():
            if old.is_file():
                return old
    return new


def _legacy_command_log_paths() -> tuple[Path, ...]:
    """Where earlier releases kept the shared log, newest layout first."""
    return logs_dir() / "commands.log", quirq_state_dir() / "commands.log"


def _iter_log_paths(log_path: str | Path | None) -> list[tuple[Path, bool]]:
    """Destinations for one entry as (path, is_shared). The shared file is the
    runner's own commands.log: capped per entry and rotated (into `archive/`,
    or onto commands.log.1 with QUIRQ_COMMAND_LOG_ARCHIVE=false), because
    every command in the process feeds it. A caller's explicit
    `log_path` is that caller's complete record (a scheduler job, a
    provisioning run): redacted, but never capped or rotated — retention there
    is the caller's business."""
    paths: list[tuple[Path, bool]] = []
    default_path = _default_command_log_path()
    if default_path is not None:
        paths.append((default_path, True))
    if log_path is not None:
        explicit_path = Path(log_path).expanduser()
        if default_path is None or os.path.abspath(str(explicit_path)) != os.path.abspath(str(default_path)):
            paths.append((explicit_path, False))
    return paths


def _warn_logging_failed(path: Path, exc: Exception) -> None:
    key = os.path.abspath(str(path))
    with _COMMAND_LOG_LOCK:
        if key in _WARNED_COMMAND_LOG_PATHS:
            return
        _WARNED_COMMAND_LOG_PATHS.add(key)
    log.warning("command log entry dropped, cannot write %s: %s", path, exc)


def _emit_logs(
    *,
    ts: str,
    label: str,
    argv: Sequence[str],
    cwd: str | Path | None,
    result: CommandResult,
    log_path: str | Path | None,
    log_output: bool = True,
) -> None:
    for path, shared in _iter_log_paths(log_path):
        try:
            head, output, key = _render_log_parts(ts, label, argv, result, cwd=cwd, cap=shared,
                                                  log_output=log_output)
            dedupe = None
            if (shared and log_output and output and _command_log_status(result) == "0" and _dedupes_command_log()
                    and head.count("\n") == _HEAD_LINES and len(head.encode("utf-8")) <= _DEDUPE_HEAD_MAX):
                data = output.encode("utf-8")
                digest = hashlib.sha256(data).hexdigest()
                # The memory keeps a digest of the command, not its (up to 60k-character) line.
                command = hashlib.sha256(repr(key).encode("utf-8", "surrogatepass")).hexdigest()
                dedupe = (command, digest, head, len(data))
            _write_log(path, head + output, rotate=shared, dedupe=dedupe)
        except Exception as exc:  # noqa: BLE001 - logging must never affect command execution
            _warn_logging_failed(path, exc)


def _render_log_entry(
    ts: str,
    label: str,
    argv: Sequence[str],
    result: CommandResult,
    *,
    cwd: str | Path | None = None,
    cap: bool = True,
    log_output: bool = True,
) -> str:
    head, output, _key = _render_log_parts(ts, label, argv, result, cwd=cwd, cap=cap, log_output=log_output)
    return head + output


def _render_log_parts(
    ts: str,
    label: str,
    argv: Sequence[str],
    result: CommandResult,
    *,
    cwd: str | Path | None = None,
    cap: bool = True,
    log_output: bool = True,
) -> tuple[str, str, tuple[str, str, str]]:
    """An entry's header lines, its output, and the key that matches earlier runs of the same command."""
    header = f"\n=== {ts} {label} ===\n" if label else f"\n=== {ts} ===\n"
    cmdline = " ".join(repr(a) if " " in a else a for a in _redact_argv(argv))
    output = _render_output(result, cap=cap) if log_output else _OUTPUT_WITHHELD
    if output and not output.endswith("\n"):
        output += "\n"
    where = str(Path(cwd).expanduser()) if cwd is not None else os.getcwd()
    head = f"{header}$ {cmdline}\ncwd: {where}\n[{_command_log_status(result)}; {result.duration_seconds:.3f}s]\n"
    return head, output, (label, cmdline, where)


def _dedupes_command_log() -> bool:
    return (os.getenv("QUIRQ_COMMAND_LOG_DEDUPE", "") or "").strip().lower() not in ("off", "false", "0")


def _archive_dir_for(log_path: Path) -> Path:
    """``<log folder>/archive/``, except for a log still at an old path: its
    archive goes to ``inbox/activity/archive/`` with the current log's, rather
    than starting a second archive in ``logs/`` or loose in the state root."""
    if log_path in _legacy_command_log_paths():
        return inbox_activity_dir() / COMMAND_LOG_ARCHIVE_DIR
    return log_path.parent / COMMAND_LOG_ARCHIVE_DIR


def archive_path_for(log_path: Path, at: datetime) -> Path:
    """``archive/commands.<stamp>.log``: the first free name at or after ``at``.

    The stamp is UTC to the second, like the visualizer's rotated timeline
    segments, so plain name order is chronological order. A stamp already taken
    steps forward a second instead of gaining a suffix, which would sort before
    the name it was meant to follow.
    """
    directory = _archive_dir_for(log_path)
    when = at.astimezone(timezone.utc).replace(microsecond=0)
    while True:
        candidate = directory / f"{log_path.stem}.{when.strftime('%Y%m%dT%H%M%SZ')}{log_path.suffix}"
        if not candidate.exists():
            return candidate
        when += timedelta(seconds=1)


def _keeps_command_log_archive() -> bool:
    """Whether a full shared log goes to ``archive/`` or replaces
    ``commands.log.1``: QUIRQ_COMMAND_LOG_ARCHIVE, true unless set to false."""
    return (os.getenv("QUIRQ_COMMAND_LOG_ARCHIVE", "") or "").strip().lower() != "false"


def _previous_command_log_path(log_path: Path) -> Path:
    """``commands.log.1``: the one earlier generation kept without the archive."""
    return log_path.with_name(f"{log_path.name}.1")


def _identity_of(f) -> tuple[int, int, bytes]:
    """(inode, size, first bytes) of an open log file."""
    st = os.fstat(f.fileno())
    return st.st_ino, st.st_size, os.pread(f.fileno(), _FILE_PREFIX_BYTES, 0)


def _same_file(remembered: tuple[int, int, bytes] | None, now: tuple[int, int, bytes] | None) -> bool:
    """Whether ``now`` is the file this process last wrote: same inode, no smaller, same first bytes."""
    return (remembered is not None and now is not None and remembered[0] == now[0] and now[1] >= remembered[1]
            and now[2][:len(remembered[2])] == remembered[2])


def _write_log(log_path: Path, entry: str, *, rotate: bool = False,
               dedupe: tuple[tuple, str, str, int] | None = None) -> None:
    """Append ``entry``, or with ``dedupe`` a reference if this process's last same-key entry had the same output."""
    # Decided under the lock after any rotation, so a reference never lands in a file without the output it names.
    entry_bytes = entry.encode("utf-8")
    with _COMMAND_LOG_LOCK:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if rotate and log_path.exists() and log_path.stat().st_size + len(entry_bytes) > _COMMAND_LOG_MAX_BYTES:
            if _keeps_command_log_archive():
                archived = archive_path_for(log_path, datetime.now(timezone.utc))
                archived.parent.mkdir(parents=True, exist_ok=True)
                log_path.replace(archived)
            else:
                # Overwrites the generation before it: at most two files. The
                # lock is per process, so if the launcher and the server both
                # rotate at the same instant, the second replace can overwrite
                # the full generation with a near-empty one. The archive's
                # unique names cannot collide; this mode accepts the loss.
                log_path.replace(_previous_command_log_path(log_path))
        if dedupe is not None and _keeps_command_log_archive():
            _write_deduped(log_path, entry_bytes, dedupe)
            return
        with log_path.open("ab") as f:
            _flock(f, True)     # never between another writer's size read and its write
            try:
                f.write(entry_bytes)
            finally:
                _flock(f, False)


def _flock(f, lock: bool) -> None:
    try:
        import fcntl
    except ImportError:         # not POSIX: nothing shares the file across processes there
        return
    fcntl.flock(f.fileno(), fcntl.LOCK_EX if lock else fcntl.LOCK_UN)


def _write_deduped(log_path: Path, entry_bytes: bytes, dedupe: tuple[tuple, str, str, int]) -> None:
    """The deduped append; the file is flocked from size read to write so a reference's offset can't go wrong."""
    with log_path.open("a+b") as f:     # appends; readable for the file's first bytes
        _flock(f, True)
        try:
            # (Without the archive, a rotation deletes the generation
            # before: its inode may come back as a new log's, and that file
            # couldn't be told from the one remembered. _write_log writes
            # every output in full then.)
            path_key = os.path.abspath(str(log_path))
            here = _identity_of(f)
            memory = _LAST_OUTPUTS.get(path_key)
            if memory is None or not _same_file(memory[0], here):
                memory = (None, OrderedDict())
            key, digest, head, size = dedupe
            if here[1] > 0 and memory[0] is not None and memory[1].get(key) == digest:
                head_bytes = head.encode("utf-8")
                marker = _OUTPUT_UNCHANGED.format(digest=digest, size=size, offset=here[1] + len(head_bytes))
                entry_bytes = head_bytes + marker.encode("utf-8")
            f.write(entry_bytes)
            f.flush()
            now = _identity_of(f)
            if memory[0] is None or memory[0][0] != now[0]:
                memory = (now, OrderedDict())       # a new file (or this write created it)
            else:
                memory = (now, memory[1])
            remembered = memory[1]
            remembered[key] = digest
            remembered.move_to_end(key)
            while len(remembered) > _DEDUPE_KEYS_MAX:
                remembered.popitem(last=False)
            _LAST_OUTPUTS[path_key] = memory
        finally:
            _flock(f, False)
