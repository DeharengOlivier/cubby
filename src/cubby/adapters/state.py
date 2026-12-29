"""Where cubby keeps its own files, and how it writes them.

Cubby's state is small and personal: the undo journal, the run ledger, the
agent's heartbeat, the log and a lock. It lives under
``$CUBBY_STATE_DIR``, else ``$XDG_STATE_HOME/cubby``, else
``~/.local/state/cubby``. On macOS the log goes to ``~/Library/Logs`` so
Console.app finds it, while the state folder is the default one.

Every path is computed when it is asked for, not at import, so the test suite
(and a user) can redirect all of it with one environment variable.

The files name what the user downloaded, so they are created readable by the
owner only.
"""

from __future__ import annotations

import io
import json
import os
import sys
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

#: Permission bits for every file cubby creates in its state folder.
PRIVATE_FILE = 0o600
PRIVATE_DIR = 0o700


def parse_json(text: str) -> Any:
    """``json.loads`` for state files: every way a line can be damaged is a decode error.

    The parser recurses once per level of nesting, so a value nested a few
    thousand levels deep raises ``RecursionError``. cubby never writes one, and
    it must cost its line only, like any other damage, rather than stop every
    read of the file.

    Raises:
        json.JSONDecodeError: ``text`` is not JSON, or is nested too deep to read.
    """
    try:
        return json.loads(text)
    except RecursionError:
        raise json.JSONDecodeError("nested too deep to read", text[:100], 0) from None


def _default_state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "cubby"


def state_dir() -> Path:
    """The folder holding the journal, ledger, heartbeat and lock."""
    explicit = os.environ.get("CUBBY_STATE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    return _default_state_dir()


def log_path() -> Path:
    """The activity log: Console.app's folder on macOS, the state folder elsewhere.

    On macOS the log leaves the state folder only while that folder is the
    default one. ``cubby install`` names the state folder to the agent
    (``CUBBY_STATE_DIR``), launchd starting it without the shell's variables,
    so the test is the folder, not whether the variable is set: otherwise the
    agent would log to the state folder while ``cubby log`` and ``cubby
    status``, run from a shell, read ``~/Library/Logs``.
    """
    if sys.platform == "darwin" and os.path.realpath(state_dir()) == os.path.realpath(
        _default_state_dir()
    ):
        return Path.home() / "Library" / "Logs" / "cubby.log"
    return state_dir() / "cubby.log"


def ensure_parent(path: Path) -> None:
    """Create ``path``'s folder, owner-only when cubby creates it."""
    path.parent.mkdir(mode=PRIVATE_DIR, parents=True, exist_ok=True)


def _ends_an_open_line(fd: int) -> bool:
    """Whether the file at ``fd`` ends in the middle of a line (a crash cut its last write)."""
    size = os.fstat(fd).st_size
    if not size:
        return False
    os.lseek(fd, size - 1, os.SEEK_SET)  # appends still go to the end
    return os.read(fd, 1) != b"\n"


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def append_line(path: Path, line: str) -> None:
    """Append one line to ``path``, creating it owner-only.

    One ``write`` of a line ending in a newline on a file opened with
    ``O_APPEND``: a crash leaves at worst a truncated last line, which every
    reader of these files skips. A last line left unfinished by an earlier
    crash is ended first, so this line never glues onto it and is lost with it.

    Raises:
        OSError: The file could not be created or written.
    """
    ensure_parent(path)
    text = line if line.endswith("\n") else line + "\n"
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, PRIVATE_FILE)
    try:
        if _ends_an_open_line(fd):
            text = "\n" + text
        _write_all(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def append_lines_durable(path: Path, lines: Sequence[str]) -> None:
    """Append ``lines`` in one write and do not return before they are on disk.

    For records that must outlive a crash that happens right after: a power
    loss or a kill leaves either all of them or a truncated last line. A last
    line left unfinished by an earlier crash is ended first, so the new lines
    never glue onto it. One ``fsync`` covers the whole group, which is what
    makes journaling a group of moves cost one disk flush instead of one each.

    Raises:
        OSError: The file could not be created, written or flushed.
    """
    ensure_parent(path)
    text = "".join(line.removesuffix("\n") + "\n" for line in lines)
    created = not path.exists()
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, PRIVATE_FILE)
    try:
        if _ends_an_open_line(fd):
            text = "\n" + text
        _write_all(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    if created:
        _fsync_folder(path.parent)


def _fsync_folder(folder: Path) -> None:
    """Make a new directory entry durable: a file created is not safe until its folder is."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace_text(path: Path, text: str) -> None:
    """Replace ``path``'s content atomically: staged beside it, then swapped.

    An interrupted replace leaves the previous content intact.

    Raises:
        OSError: The file could not be written. The original is untouched.
    """
    ensure_parent(path)
    staging = path.with_name(path.name + ".staging")
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE_FILE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        staging.replace(path)
    except OSError:
        staging.unlink(missing_ok=True)
        raise


def read_lines(path: Path) -> list[str]:
    """Non-empty lines of ``path``; an absent file has none.

    Raises:
        OSError: The file exists but cannot be read.
    """
    try:
        raw = path.read_text("utf-8", errors="replace")
    except FileNotFoundError:
        return []
    # Split on "\n" only, the one separator append_line writes. str.splitlines()
    # also breaks on U+2028, U+0085 and others, which JSON leaves unescaped, so a
    # file named with one of them tore its journal line in two.
    return [line for line in raw.split("\n") if line.strip()]


def iter_lines(path: Path, start: int = 0) -> Iterator[str]:
    """The lines :func:`read_lines` returns, read one at a time.

    For a file too large to hold whole. The file is decoded as ``read_lines``
    decodes it (UTF-8, damage replaced, ``\\r`` and ``\\r\\n`` read as ``\\n``)
    and split on ``\\n`` only, for the same reason. ``start`` is a byte offset
    at the beginning of a line, to read only what was appended since.

    Raises:
        OSError: The file exists but cannot be read.
    """
    try:
        raw = path.open("rb")
    except FileNotFoundError:
        return
    raw.seek(start)
    with io.TextIOWrapper(raw, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stripped = line.removesuffix("\n")
            if stripped.strip():
                yield stripped


def replace_lines(path: Path, lines: Iterable[str]) -> None:
    """Replace ``path``'s content with ``lines`` atomically, one line at a time.

    Like :func:`replace_text`, without holding the new content whole: an
    interrupted replace, a failed write or a failed read of ``lines`` leaves the
    previous content intact.

    Raises:
        OSError: The file could not be written. The original is untouched.
    """
    ensure_parent(path)
    staging = path.with_name(path.name + ".staging")
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE_FILE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for line in lines:
                handle.write(line + "\n")
        staging.replace(path)
    except BaseException:
        # Also on an interrupt: a half-written copy of the journal must not
        # linger beside it.
        staging.unlink(missing_ok=True)
        raise


def keep_last_lines(path: Path, *, max_bytes: int, keep: int) -> None:
    """Bound an append-only file: past ``max_bytes``, keep its last ``keep`` lines.

    Raises:
        OSError: The file could not be rewritten. It is left as it was.
    """
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return
    if size <= max_bytes:
        return
    lines = read_lines(path)[-keep:]
    replace_text(path, "".join(line + "\n" for line in lines))
