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

Nothing here moves a file back or deletes one but the half-finished source name
of a hard-link move: undoing stays the user's decision, taken with ``cubby undo``.
"""

from __future__ import annotations

import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..adapters.filesystem import identity, same_file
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


def _arrived(intent: Intent, *, source_gone: bool) -> bool:
    """Whether the file the intent names is at its destination.

    The identity recorded before the move is the file's own: a rename or a hard
    link keeps it. A copying move (another disk) cannot keep the inode, so when
    the source is gone, the same size and time are taken as the same file.

    Raises:
        OSError: The destination cannot be examined.
    """
    if intent.ident is None or not _lexists(intent.destination):
        return False
    if same_file(intent.destination, intent.ident):
        return True
    info = intent.destination.lstat()
    return (
        source_gone
        and stat.S_ISREG(info.st_mode)
        and (info.st_size, info.st_mtime_ns) == intent.ident[2:]
    )


def _two_names(source: Path, destination: Path) -> bool:
    """Whether both names lead to one file (a link made, the old name not yet removed)."""
    old, new = source.lstat(), destination.lstat()
    return (old.st_dev, old.st_ino) == (new.st_dev, new.st_ino)


def _settle(journal: Journal, intent: Intent) -> str:
    """Resolve one intent. Returns ``"moved"`` or ``"withdrawn"``.

    Raises:
        OSError: The filesystem or the journal could not be read or written.
    """
    source_there = _lexists(intent.source)
    if intent.op == "dedupe":
        if not source_there and _lexists(intent.destination):
            _complete(journal, intent)
            return "moved"
    elif _arrived(intent, source_gone=not source_there):
        if source_there and _two_names(intent.source, intent.destination):
            intent.source.unlink()  # finish the move the crash cut in two
        _complete(journal, intent)
        return "moved"
    journal.void(intent.run, intent.seq)
    return "withdrawn"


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
            outcome = _settle(journal, intent)
        except OSError as exc:
            result.failed += 1
            log(f"could not tell whether {intent.source.name} was moved: {exc}")
            continue
        if outcome == "moved":
            result.moved += 1
            log(f"recovered {intent.source.name}: moved before the crash, now undoable")
        else:
            result.withdrawn += 1
    return result


__all__ = ["Recovered", "recover"]
