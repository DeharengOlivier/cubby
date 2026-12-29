"""Undo use case: put the files of a run back where they came from."""

from __future__ import annotations

import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters.filesystem import (
    discard_partial,
    marker_path,
    move_no_clobber,
    partial_path,
    same_file,
    unique_destination,
)
from ..adapters.journal import Entry, Journal, Run
from ..adapters.ui import os_error_text
from .recovery import held_by, recover

Logger = Callable[[str], None]


def _noop(_: str) -> None:
    return None


@dataclass
class UndoResult:
    """What an undo did. ``failed`` entries stay pending and can be retried."""

    run_id: str | None = None
    restored: int = 0
    gone: int = 0  # no longer where the run put them
    replaced: int = 0  # another file stands there now: left alone
    failed: list[str] = field(default_factory=list)


def _restore(entry: Entry) -> str:
    """Put one entry back. Returns the name it was restored under.

    Raises:
        OSError: The file could not be put back; nothing was changed.
    """
    entry.source.parent.mkdir(parents=True, exist_ok=True)
    if entry.op != "dedupe":
        finished = _finish_interrupted_undo(entry)
        if finished is not None:
            _remove_emptied(entry.destination.parent, entry.source.parent)
            return finished.name
    target = unique_destination(entry.source.parent, entry.source.name)
    if entry.op == "dedupe":
        # The run deleted this duplicate because the same bytes were already
        # filed at the destination. That filed copy stays where it is; the
        # duplicate is recreated from it.
        shutil.copy2(entry.destination, target)
    else:
        move_no_clobber(entry.destination, target)
        _remove_emptied(entry.destination.parent, entry.source.parent)
    return target.name


def _finish_interrupted_undo(entry: Entry) -> Path | None:
    """Settle what an earlier undo of ``entry``, cut by a crash, left beside the original name.

    An undo across disks copies to a partial name beside the name it files under,
    places the copy, then deletes the filed one; it is not journaled, so nothing
    but this look at the files can tell. That name is the original, or, when the
    original was taken, the first free numbered one (``a (1).txt``): each name an
    undo would try is looked at, in order, up to the first numbered one that is free
    (the original itself may be free: it was freed after the cut). A partial
    is always removed (the filed copy is whole). A mark stays only while a file
    placed by that undo can be vouched for: when the file at its name holds, byte
    for byte, everything of the filed copy, the filed copy is deleted and the undo
    is complete (the name is returned). Anything else at a name is someone's file:
    it is left, the mark goes, and the next name is looked at. None when no undo
    was finished.

    Raises:
        OSError: A leftover could not be examined or removed.
    """
    original = entry.source
    for candidate in _names_an_undo_would_try(original):
        discard_partial(partial_path(candidate))
        marker = marker_path(candidate)
        placed = _still_there(marker)
        finished = placed and _still_there(candidate) and held_by(entry.destination, candidate)
        if finished:
            discard_partial(entry.destination)
        discard_partial(marker)
        if finished:
            return candidate
        # The original name may have been freed since the undo was cut under a
        # numbered one: look past it. A free numbered name ends the scan (an
        # undo would have filed there, so nothing earlier can be beyond it).
        if candidate != original and not _still_there(candidate):
            return None
    return None  # unreachable: the sequence ends at a free name


def _names_an_undo_would_try(original: Path) -> Iterator[Path]:
    """``original``, then ``a (1).txt``, ``a (2).txt``... as ``unique_destination`` numbers them."""
    yield original
    counter = 1
    while True:
        yield original.with_name(f"{original.stem} ({counter}){original.suffix}")
        counter += 1


def _remove_emptied(folder: Path, top: Path) -> None:
    """Remove ``folder`` and its parents below ``top`` while they are empty.

    These are the folders the run filed into (a category, a month); once undo
    has taken everything back out, they go too, even one that was already
    there, empty, before the run. ``rmdir`` removes an empty folder only, so
    nothing anyone put there can be lost, and ``top``, the folder the file came
    from, always stays, as does anything outside it. A folder that cannot be
    removed is left: an empty folder is untidy, not a reason to fail the undo
    of a file that is already back.
    """
    while folder != top and folder.is_relative_to(top):
        try:
            folder.rmdir()
        except OSError:
            return  # not empty (or not ours to remove): it stays, and so do its parents
        folder = folder.parent


def _still_there(path: Path) -> bool:
    """Whether anything (a dangling symlink too) is at ``path``.

    Raises:
        OSError: It cannot be told (a folder on the way is unreadable), which
            is not the same as the file being gone.
    """
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _skip_message(entry: Entry) -> str:
    if entry.op == "dedupe":
        return (
            f"skip (the copy kept at {entry.destination} changed or was replaced since "
            f"the run, so the duplicate is not recreated from it): {entry.source.name}"
        )
    return (
        f"skip (changed or replaced since the run: {entry.destination} is left "
        f"in place; move it back to {entry.source} by hand if it is yours): "
        f"{entry.source.name}"
    )


def undo_run(journal: Journal, run_id: str | None = None, *, log: Logger = _noop) -> UndoResult:
    """Reverse one recorded run: the given one, else the latest with anything left.

    Entries are undone newest first. Every entry that can be restored is, even
    if another cannot: an undo that stops at the first problem is worse than
    one that puts back everything it can and says what it could not. An entry
    whose file no longer exists, or was changed or replaced since the run, is
    settled; one that fails or cannot be checked (a permission, a full disk)
    stays pending, so running undo again retries it.

    A run that was cut short by a crash is recovered first: a move announced
    to the journal and made, but never recorded, is found by looking at the
    files (see :mod:`cubby.app.recovery`) and is then undone like the others.

    Raises:
        OSError: The journal could not be read.
        KeyError: ``run_id`` names no run in the journal.
    """
    recover(journal, full=True, log=log)
    run: Run | None
    if run_id is None:
        run = journal.last_pending_run()
    else:
        run = journal.run(run_id)
        if run is None:
            raise KeyError(run_id)
    result = UndoResult(run_id=run.run_id if run else None)
    if run is None or not run.pending:
        log("nothing to undo")
        return result

    for entry in reversed(run.pending):
        try:
            if not _still_there(entry.destination):
                name = None
                result.gone += 1
                log(f"skip (no longer at {entry.destination}): {entry.source.name}")
            elif entry.ident is not None and not same_file(entry.destination, entry.ident):
                # Another file took the name, or the file was changed since:
                # moving it could take a file cubby never moved, so it stays,
                # and the user decides (the file is named, and where it went).
                name = None
                result.replaced += 1
                log(_skip_message(entry))
            else:
                name = _restore(entry)
        except OSError as exc:
            log(
                f"pending (cannot restore {entry.destination.name}): {os_error_text(exc)}; "
                f"fix the cause, then retry with 'cubby undo --run {run.run_id}'"
            )
            result.failed.append(entry.destination.name)
            continue
        if name is None:
            journal.settle(entry, "gone")
            continue
        journal.settle(entry, "restored")
        wanted = entry.source.name
        log(
            f"restored {wanted}"
            if name == wanted
            else f"restored {wanted} as {name} ({wanted} is taken)"
        )
        result.restored += 1
    return result


def undo_last_run(journal: Journal, *, log: Logger = _noop) -> int:
    """Reverse the latest run with anything left to undo. Returns files put back.

    Raises:
        OSError: The journal could not be read or written.
    """
    return undo_run(journal, log=log).restored
