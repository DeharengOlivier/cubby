"""Recovery after a crash between a move and its journal line.

The sorter journals a group of intents, flushes them, moves the files, then
journals each completed move. A process killed in between leaves intents that
nothing completed. For each one the filesystem tells what happened:

- the file is at the destination (it is the file the intent names): it moved,
  and the move is journaled now, so ``cubby undo`` can put it back;
- the file is still at its source, or is nowhere: it did not move (or there is
  nothing to put back), and the intent is withdrawn;
- both names lead to the file (a hard-link move cut between linking and
  unlinking): the move is finished, then journaled;
- for a duplicate that was to be deleted: the source is gone and the kept copy
  stands, so the deletion is journaled as a ``dedupe``; the source still there
  means nothing happened.

- a move across disks copies to a partial name beside the destination, renames it
  into place once whole, and deletes the source last. A crash leaves a partial
  copy (removed here, the source being still there), or the whole copy at the
  destination, vouched for by a mark file, with the source still in place or half
  removed: the move is then finished, but only once every file of the source is
  found, byte for byte, in the copy, so nothing is deleted that is not held
  elsewhere. A look-alike at the destination with no mark is never taken as the copy.

Nothing here moves a file back or deletes one but the half-finished source name
of a hard-link move, a partial copy, and a source whose every file the destination
holds: undoing stays the user's decision, taken with ``cubby undo``.
"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..adapters.filesystem import (
    Identity,
    discard_partial,
    files_identical,
    identity,
    marker_path,
    partial_path,
    same_file,
)
from ..adapters.journal import Entry, Intent, Journal

Logger = Callable[[str], None]


def _noop(_: str) -> None:
    return None


@dataclass
class Recovered:
    """What a recovery settled. ``failed`` intents stay unfinished and are retried."""

    moved: int = 0  # the file had moved: journaled now
    withdrawn: int = 0  # it had not
    failed: int = 0


def _lexists(path: Path) -> bool:
    """Whether anything is at ``path``.

    Raises:
        OSError: It cannot be told (a folder on the way is unreadable).
    """
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _arrived(intent: Intent, *, source_gone: bool, two_names: bool) -> bool:
    """Whether the file the intent names is at its destination.

    The identity recorded before the move is the file's own: a rename or a hard
    link keeps it. Three tests, from the strongest:

    1. Inode, size and time all match: the file is untouched since it was
       planned.
    2. The inode matches, the size or time do not, and the source name is gone
       (a rename) or leads to the same file (a link not yet unlinked). The
       file was written to between its plan and its move (a download finishing,
       an editor saving), which is common and must not make it unrecoverable.
       The inode alone is enough here: the destination name was free when it
       was planned and was announced before anything moved, the source name no
       longer holds the file, and for another file to carry the same inode
       there, the source would have to be deleted and its inode number reused by
       a new file created at exactly that destination name, in the seconds of
       a crash window. The device number is left out, as in
       :func:`same_file`. While the source still stands as a different file
       from the destination, a modified file is never taken as moved.
    3. A copying move (another disk) cannot keep the inode: with the source
       gone, the same size and time are taken as the same file.

    The identity is read again when the group is flushed (see the sorter), so
    only a change between that read and the rename can reach test 2 or fail.
    An intent with no readable identity is never taken as moved.

    Raises:
        OSError: The destination cannot be examined.
    """
    if intent.ident is None or not _lexists(intent.destination):
        return False
    if same_file(intent.destination, intent.ident):
        return True
    info = intent.destination.lstat()
    if not stat.S_ISREG(info.st_mode):
        return False
    if info.st_ino == intent.ident[1] and (source_gone or two_names):
        return True
    return source_gone and (info.st_size, info.st_mtime_ns) == intent.ident[2:]


def _two_names(source: Path, destination: Path) -> bool:
    """Whether both names lead to one file (a link made, the old name not yet removed)."""
    old, new = source.lstat(), destination.lstat()
    return (old.st_dev, old.st_ino) == (new.st_dev, new.st_ino)


def _is_the_kept_copy(intent: Intent) -> bool:
    """Whether a regular file of the duplicate's size stands where the copy was kept.

    The duplicate was deleted only after its bytes matched the kept copy, so the
    copy has the size the source had at the flush. Anything else at the name (a
    folder, a longer file) means the source was removed by someone else, and no
    deletion is recorded: undo would otherwise recreate a file the user deleted.

    Raises:
        OSError: The destination cannot be examined.
    """
    if intent.ident is None or not _lexists(intent.destination):
        return False
    info = intent.destination.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_size == intent.ident[2]


def _joined(intent: Intent) -> bool:
    return _two_names(intent.source, intent.destination)


def held_by(source: Path, copy: Path) -> bool:
    """Whether every entry of ``source`` is in ``copy``, a file for a file, byte for byte.

    ``source`` may be a file or a folder, whole or half removed. Links must point
    to the same target; anything that is not a file, a folder or a link is never
    held. Extra entries in ``copy`` do not matter: only what would be deleted does.

    Raises:
        OSError: An entry cannot be examined.
    """
    info = source.lstat()
    if stat.S_ISLNK(info.st_mode):
        return copy.is_symlink() and source.readlink() == copy.readlink()
    if stat.S_ISREG(info.st_mode):
        return files_identical(source, copy)
    if not stat.S_ISDIR(info.st_mode) or not copy.is_dir() or copy.is_symlink():
        return False
    with os.scandir(source) as entries:
        names = sorted(entry.name for entry in entries)
    return all(_lexists(copy / name) and held_by(source / name, copy / name) for name in names)


def _finish_copying_move(intent: Intent) -> bool:
    """Complete a move across disks whose copy is whole but whose source is not gone.

    Only when the source is the file or folder the intent planned (a file is
    checked by its recorded identity; a folder cannot be, once half removed)
    and the destination holds all of it. Then the source is deleted, as the move
    would have, and the move can be journaled.

    Raises:
        OSError: Either side cannot be examined or the source cannot be removed.
    """
    if intent.ident is None or not _lexists(intent.destination):
        return False
    source_info = intent.source.lstat()
    if stat.S_ISDIR(source_info.st_mode):
        if not intent.destination.is_dir():
            return False
    elif not same_file(intent.source, intent.ident):
        return False
    if not held_by(intent.source, intent.destination):
        return False
    if stat.S_ISDIR(source_info.st_mode):
        shutil.rmtree(intent.source)
    else:
        intent.source.unlink()
    return True


def _tidy_copying_move(intent: Intent, *, source_there: bool) -> bool:
    """Settle what a copying move left beside its destination.

    With the source still standing a partial copy is never the only one, so it is
    removed; the mark of a copy renamed into place is kept only while it can
    still vouch for a move to finish. Returns whether the move was finished
    (every file of the source is in the copy the mark vouches for).

    Raises:
        OSError: A leftover could not be examined or removed.
    """
    if intent.op != "move":
        return False
    marker = marker_path(intent.destination)
    finished = source_there and _lexists(marker) and _finish_copying_move(intent)
    if source_there:
        discard_partial(partial_path(intent.destination))
    discard_partial(marker)
    return finished


def _copy_vouched_for(intent: Intent, *, source_there: bool) -> bool:
    """Whether a finished copying move was cut just before its mark was removed.

    The mark stands, the source is gone and the destination exists: the copy was
    placed and the source deleted, only the cleanup is missing. A copy has its own
    inode, so a folder (and a file whose time changed) cannot be matched by
    identity; the mark is what says the destination is the copy this move made.

    Raises:
        OSError: A leftover could not be examined.
    """
    return (
        intent.op == "move"
        and intent.ident is not None
        and not source_there
        and _lexists(marker_path(intent.destination))
        and _lexists(intent.destination)
        and _looks_like_the_copy(intent.destination, intent.ident, intent.is_dir)
    )


#: How far a copy's time may differ from its source's (FAT and exFAT keep two-second steps).
_TIME_STEP_NS = 2_000_000_000


def _looks_like_the_copy(destination: Path, ident: Identity, planned_dir: bool | None) -> bool:
    """Whether what stands at ``destination`` still fits the file or folder the move planned.

    A stale mark (the crash came between the mark and the placement) must not
    vouch for something another program put at the name once the source was
    gone. A copy keeps its source's size and time (``copy2``), so a file or link
    is matched on both; a folder can only be told from a non-folder, as its
    identity records a file near its top, not the folder itself. When the intent
    recorded what was planned (``planned_dir``), a folder is vouched for only
    where a folder was planned and a file only where a file was; an intent that
    did not record it (written before 0.5.2) keeps the looser test.

    Raises:
        OSError: The destination cannot be examined.
    """
    info = destination.lstat()
    is_dir = stat.S_ISDIR(info.st_mode)
    if planned_dir is not None and is_dir != planned_dir:
        return False
    if is_dir:
        return True
    return info.st_size == ident[2] and abs(info.st_mtime_ns - ident[3]) < _TIME_STEP_NS


def _settle(journal: Journal, intent: Intent) -> bool:
    """Resolve one intent. Returns whether the file had moved (else it was withdrawn).

    Raises:
        OSError: The filesystem or the journal could not be read or written.
    """
    source_there = _lexists(intent.source)
    vouched = _copy_vouched_for(intent, source_there=source_there)
    if _tidy_copying_move(intent, source_there=source_there) or vouched:
        _complete(journal, intent)
        return True
    if intent.op == "dedupe":
        if not source_there and _is_the_kept_copy(intent):
            _complete(journal, intent)
            return True
    elif _arrived(
        intent,
        source_gone=not source_there,
        two_names=source_there and _lexists(intent.destination) and _joined(intent),
    ):
        if source_there and _joined(intent):
            intent.source.unlink()  # finish the move the crash cut in two
        _complete(journal, intent)
        return True
    journal.void(intent.run, intent.seq)
    return False


def _complete(journal: Journal, intent: Intent) -> None:
    journal.record(
        Entry(
            intent.run,
            intent.seq,
            intent.op,
            intent.source,
            intent.destination,
            identity(intent.destination),
        )
    )


def recover(journal: Journal, *, full: bool, log: Logger = _noop) -> Recovered:
    """Settle the intents a crash left unfinished.

    ``full`` reads the whole journal (``cubby undo`` does); otherwise only what
    was appended since the last pass that ended clean (see
    :meth:`Journal.mark_clean`). One intent that cannot be settled does not
    stop the others: it is counted in ``failed`` and found again next time.

    Raises:
        OSError: The journal could not be read.
    """
    result = Recovered()
    for intent in journal.unfinished(0 if full else journal.clean_offset()):
        try:
            moved = _settle(journal, intent)
        except OSError as exc:
            result.failed += 1
            log(f"could not tell whether {intent.source.name} was moved: {exc}")
            continue
        if moved:
            result.moved += 1
            log(f"recovered {intent.source.name}: moved before the crash, now undoable")
        else:
            result.withdrawn += 1
    return result


__all__ = ["Recovered", "recover"]
