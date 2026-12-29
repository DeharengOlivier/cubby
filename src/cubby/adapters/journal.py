"""Append-only move journal, so that every move cubby makes can be undone.

This is the only way back from an automated operation on the user's files, so
it is built to survive the crash it exists for.

Format (version 2), one JSON object per line, appended as each move happens::

    {"v": 2, "run": "<id>", "seq": 0, "op": "move",   "from": "...", "to": "..."}
    {"v": 2, "run": "<id>", "seq": 1, "op": "dedupe", "from": "...", "to": "..."}
    {"v": 2, "run": "<id>", "seq": 0, "op": "restored"}
    {"v": 2, "run": "<id>", "seq": 1, "op": "gone"}
    {"v": 2, "run": "<id>", "seq": 2, "op": "intent", "from": "...", "to": "...", "id": [...]}
    {"v": 2, "run": "<id>", "seq": 2, "op": "void"}

- A move is recorded right after it happens, not at the end of the run, so a
  run that fails or is killed part way still leaves every completed move
  undoable.
- A move is also announced before it happens. The sorter writes the ``intent``
  of a group of moves (about 64) and flushes them to disk with one ``fsync``,
  then moves the files, then writes each ``move`` as above. The ``move`` of a
  seq completes its intent; ``void`` withdraws an intent whose file did not
  move. A crash between the move and its ``move`` line leaves an intent with
  no completion: ``cubby.app.recovery`` looks at the filesystem, at the start
  of the next pass and of every undo, and writes the completion or the
  ``void``. ``id`` of an intent is the source's identity before the move; ``dir`` (optional,
  absent when unknown) says whether the source is a folder. Readers that do not
  know ``dir`` ignore it, as they ignore the whole intent.
- Readers of 0.3 and 0.4 skip an op they do not know, so they read a journal
  with intents as one without: the moves they see are the completions. They
  cannot recover an unfinished intent; the next 0.5 run or undo does.
- ``dedupe`` records a duplicate that was deleted because a byte-identical copy
  already sat at ``to``; undoing it copies ``to`` back to ``from``.
- Undo never rewrites history: it appends ``restored`` (put back) or ``gone``
  (nothing left to put back) for each entry it settles. An entry that failed to
  restore stays pending, so the next ``cubby undo`` retries it.
- Version 1 lines (``{"ts": ..., "moves": [...]}``, one line per run, written
  by cubby 0.1) are still read, as runs of plain moves.
- A damaged line (a crash mid-append) is skipped, never fatal.
- Past :data:`MAX_BYTES` the oldest runs that have nothing left to undo are
  dropped (the :data:`KEEP_RUNS` most recent always stay). What can still be
  undone is never dropped, so the file is bounded by the moves not yet undone.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from . import state
from .filesystem import Identity

VERSION = 2
MAX_BYTES = 5_000_000
KEEP_RUNS = 200
#: Beside the journal: its size after the last compaction and its inode, so the next
#: process (a new ``cubby run``) need not read a journal that cannot shrink.
HINT_SUFFIX = ".compacted"

#: Beside the journal: its size and inode when every intent before that size was
#: resolved, so the next pass looks for unfinished intents after that offset only.
CLEAN_SUFFIX = ".clean"

MoveOp = Literal["move", "dedupe"]
Resolution = Literal["restored", "gone"]
Warn = Callable[[str], None]


def default_journal_path() -> Path:
    return state.state_dir() / "journal.jsonl"


def new_run_id() -> str:
    """A sortable, unique identifier for one sort run.

    64 random bits after the second: two runs that share an id share a journal
    entry list, and undoing one would revert both. 32 bits collided in CI
    (2 of 5 000 ids drawn in one second, a 0.3% chance by the birthday bound).
    """
    return f"{datetime.now():%Y%m%dT%H%M%S}-{secrets.token_hex(8)}"


@dataclass(frozen=True)
class Entry:
    """One recorded move of a run."""

    run: str
    seq: int
    op: MoveOp
    source: Path  # where the file was before the run
    destination: Path  # where the run put it (or the kept copy, for dedupe)
    # The destination's identity right after the move; None before 0.3. Undo
    # compares it, so it never moves a different file found under that name.
    ident: Identity | None = None


@dataclass(frozen=True)
class Intent:
    """A move announced to the journal before it was made."""

    run: str
    seq: int
    op: MoveOp
    source: Path
    destination: Path
    # The source's identity before the move: a rename keeps it, so recovery
    # recognises the file at the destination by it. None when it could not be read.
    ident: Identity | None = None
    # Whether the source is a folder (True) or not (False); None when unknown
    # (an intent written before 0.5.2, or a source that could not be read).
    is_dir: bool | None = None


@dataclass
class Run:
    """A run as read back from the journal."""

    run_id: str
    entries: list[Entry] = field(default_factory=list)
    settled: dict[int, Resolution] = field(default_factory=dict)

    @property
    def pending(self) -> list[Entry]:
        """Entries not yet restored or given up on, in the order they happened."""
        return [e for e in self.entries if e.seq not in self.settled]


def _ignore(_: str) -> None:
    return None


class Journal:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_journal_path()
        # Size after the last compaction by this object. What compaction keeps is
        # still undoable, so it can stay above MAX_BYTES; trying again before the
        # file has doubled would re-read it every pass to drop nothing. Another
        # process (every ``cubby run``) learns it from the hint file instead.
        self._compacted_size = 0

    # --- writing -------------------------------------------------------------

    def _append(self, record: dict[str, Any]) -> None:
        state.append_line(self.path, json.dumps({"v": VERSION, **record}))

    def record(self, entry: Entry) -> None:
        """Append one move, right after it happened.

        Raises:
            OSError: The journal could not be written.
        """
        self._append(
            {
                "run": entry.run,
                "seq": entry.seq,
                "op": entry.op,
                "from": str(entry.source),
                "to": str(entry.destination),
                **({"id": list(entry.ident)} if entry.ident else {}),
            }
        )

    def intend(self, intents: Sequence[Intent]) -> None:
        """Announce moves before making them; returns once they are on disk.

        One flush covers the group, whatever its size.

        Raises:
            OSError: The intents could not be written or flushed. None of the
                moves may be made as if they had been.
        """
        state.append_lines_durable(
            self.path,
            [
                json.dumps(
                    {
                        "v": VERSION,
                        "run": i.run,
                        "seq": i.seq,
                        "op": "intent",
                        "from": str(i.source),
                        "to": str(i.destination),
                        "kind": i.op,
                        **({"id": list(i.ident)} if i.ident else {}),
                        **({"dir": i.is_dir} if i.is_dir is not None else {}),
                    }
                )
                for i in intents
            ],
        )

    def void(self, run: str, seq: int) -> None:
        """Withdraw the intent ``seq`` of ``run``: its file did not move.

        Raises:
            OSError: The journal could not be written.
        """
        self._append({"run": run, "seq": seq, "op": "void"})

    def settle(self, entry: Entry, resolution: Resolution) -> None:
        """Mark ``entry`` as dealt with by an undo.

        Raises:
            OSError: The journal could not be written.
        """
        self._append({"run": entry.run, "seq": entry.seq, "op": resolution})

    def compact(self) -> None:
        """Drop the oldest runs once the file passes :data:`MAX_BYTES`.

        When what remains is still above the limit, the next attempt waits until
        the file has doubled, so a long-lived agent pays for compaction in
        proportion to what it writes, not once per pass.

        Raises:
            OSError: The journal could not be rewritten. It is left untouched.
        """
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return
        size = stat.st_size
        if size <= MAX_BYTES:
            return
        if size < self._compacted_size:
            self._compacted_size = 0  # rewritten or removed since: start afresh
        remembered = max(self._compacted_size, self._hinted_size(stat))
        if size <= 2 * remembered:
            return
        # Two streamed reads rather than one whole: the journal holds every move
        # still undoable, and holding it whole (text, lines and parsed fields)
        # cost three times its size at every compaction.
        census = _Census()
        for line in state.iter_lines(self.path):
            census.add(line)
        # Recent runs stay for history; a run with anything left to undo stays
        # whatever its age, because dropping it would take away its way back.
        keep = census.worth_keeping(KEEP_RUNS)
        if not census.keys <= keep:
            lines = state.iter_lines(self.path)
            state.replace_lines(self.path, (line for line in lines if _run_of(line) in keep))
        after = self.path.stat()
        self._compacted_size = after.st_size
        state.replace_text(self._hint_path, f"{after.st_size} {after.st_ino}\n")

    @property
    def _hint_path(self) -> Path:
        return self.path.with_name(self.path.name + HINT_SUFFIX)

    def _hinted_size(self, stat: os.stat_result) -> int:
        """The size another process left after its last compaction, 0 if unknown.

        The hint names the file it describes by its inode, which a rewrite
        changes, and cannot exceed the file's size, which only grows by
        appending. A missing, damaged or stale hint is 0: the cost is one
        compaction attempt, never a lost entry.
        """
        try:
            parts = self._hint_path.read_text("ascii").split()
            size, inode = (int(part) for part in parts)
        except (OSError, ValueError):
            return 0
        if not 0 <= size <= stat.st_size or inode != stat.st_ino:
            return 0
        return size

    # --- unfinished intents --------------------------------------------------

    @property
    def _clean_path(self) -> Path:
        return self.path.with_name(self.path.name + CLEAN_SUFFIX)

    def clean_offset(self) -> int:
        """Where to start looking for unfinished intents: 0 (everywhere) when unknown.

        The mark names the file it describes by its inode, which a rewrite
        changes, and cannot exceed its size, which only grows by appending. A
        missing, damaged or stale mark is 0: the cost is a longer read, never
        a missed intent.
        """
        try:
            parts = self._clean_path.read_text("ascii").split()
            size, inode = (int(part) for part in parts)
            stat = self.path.stat()
        except (OSError, ValueError):
            return 0
        return size if 0 <= size <= stat.st_size and inode == stat.st_ino else 0

    def mark_clean(self) -> None:
        """Record that every intent written so far is resolved.

        Raises:
            OSError: The mark could not be written (the next pass reads more).
        """
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return
        state.replace_text(self._clean_path, f"{stat.st_size} {stat.st_ino}\n")

    def unfinished(self, start: int = 0) -> list[Intent]:
        """The intents from byte ``start`` on that nothing completed, withdrew or settled.

        Raises:
            OSError: The journal exists but cannot be read.
        """
        waiting: dict[tuple[str, int], Intent] = {}
        for line in state.iter_lines(self.path, start):
            # A line can only change the answer if it is an intent or something is
            # waiting for a resolution: a journal without intents is not parsed at all.
            if not waiting and '"intent"' not in line:
                continue
            for run, seq, op, source, destination, ident, kind, is_dir in _records(line):
                if op == "intent":
                    intent = Intent(run, seq, kind, Path(source), Path(destination), ident, is_dir)
                    waiting[run, seq] = intent
                else:
                    waiting.pop((run, seq), None)
        return list(waiting.values())

    # --- reading -------------------------------------------------------------

    def runs(self) -> list[Run]:
        """Every run in the journal, oldest first.

        Raises:
            OSError: The journal exists but cannot be read.
        """
        return _build(state.read_lines(self.path), wanted=None)

    def run(self, run_id: str) -> Run | None:
        """One run, building the entries of that run only.

        Raises:
            OSError: The journal exists but cannot be read.
        """
        found = _build(state.read_lines(self.path), wanted=run_id)
        return found[0] if found else None

    def last_pending_run(self) -> Run | None:
        """The most recent run with something left to undo.

        Raises:
            OSError: The journal exists but cannot be read.
        """
        groups = _group(state.read_lines(self.path))
        for run_id in reversed(groups):
            if _count(groups[run_id])[1]:
                return _run_from(run_id, groups[run_id])
        return None

    def tallies(self) -> dict[str, tuple[int, int]]:
        """Each run's number of moves and of moves still to undo, oldest run first.

        What ``cubby history`` needs, without building a single entry.

        Raises:
            OSError: The journal exists but cannot be read.
        """
        return _tally(state.read_lines(self.path))


def _v1_run_id(line: str) -> str:
    """A version 1 run's id: derived from its content, so it survives compaction."""
    return "v1-" + hashlib.sha256(line.encode("utf-8")).hexdigest()[:12]


def _group(lines: list[str], wanted: str | None = None) -> dict[str, list[_Fields]]:
    """The validated fields of ``lines`` per run, in order; only ``wanted`` if given."""
    groups: dict[str, list[_Fields]] = {}
    for line in lines:
        for fields in _fields(line):
            if wanted is None or fields[0] == wanted:
                groups.setdefault(fields[0], []).append(fields)
    return groups


def _count(fields: list[_Fields]) -> tuple[int, int]:
    """A run's moves, and those not settled yet (see ``Run.pending``)."""
    moves = [seq for _, seq, op, *_ in fields if op in ("move", "dedupe")]
    settled = {seq for _, seq, op, *_ in fields if op not in ("move", "dedupe")}
    return len(moves), sum(1 for seq in moves if seq not in settled)


def _run_from(run_id: str, fields: list[_Fields]) -> Run | None:
    """The run the fields describe, or None if it has no move."""
    run = Run(run_id)
    for _, seq, op, source, destination, ident in fields:
        if op == "move" or op == "dedupe":  # noqa: PLR1714 - `in` does not narrow for mypy
            run.entries.append(Entry(run_id, seq, op, Path(source), Path(destination), ident))
        else:
            run.settled[seq] = op
    return run if run.entries else None


def _build(lines: list[str], wanted: str | None) -> list[Run]:
    """The runs of ``lines`` with moves, oldest first; only ``wanted`` if given."""
    runs = (_run_from(run_id, fields) for run_id, fields in _group(lines, wanted).items())
    return [run for run in runs if run is not None]


def _tally(lines: list[str]) -> dict[str, tuple[int, int]]:
    """Moves and pending moves per run with moves, oldest first."""
    counts = {run_id: _count(fields) for run_id, fields in _group(lines).items()}
    return {run_id: count for run_id, count in counts.items() if count[0]}


@dataclass
class _RunCensus:
    """What compaction must know of one run: whether it moved anything, and what is left."""

    moved: bool = False
    unsettled: set[int] = field(default_factory=set)  # moves not settled so far
    settled: set[int] = field(default_factory=set)
    announced: set[int] = field(default_factory=set)  # intents nothing resolved so far


class _Census:
    """The journal as compaction sees it, gathered one line at a time.

    Holds sequence numbers, not lines or parsed entries, so a compaction of a
    journal of 200 000 undoable moves holds a few megabytes, not the journal.
    It answers what :func:`_tally` answered about the whole list of lines.
    """

    def __init__(self) -> None:
        self.runs: dict[str, _RunCensus] = {}  # in order of first appearance, as _group
        self.keys: set[str | None] = set()  # every line's run as _run_of keys it

    def add(self, line: str) -> None:
        self.keys.add(_run_of(line))
        if '"intent"' in line or '"void"' in line:
            for run_id, seq, op, *_ in _records(line):
                run = self.runs.setdefault(run_id, _RunCensus())
                if op == "intent":
                    run.announced.add(seq)
                else:
                    run.announced.discard(seq)
        for run_id, seq, op, *_ in _fields(line):
            run = self.runs.setdefault(run_id, _RunCensus())
            run.announced.discard(seq)
            if op == "move" or op == "dedupe":  # noqa: PLR1714 - as in _run_from
                run.moved = True
                if seq not in run.settled:
                    run.unsettled.add(seq)
            else:
                run.settled.add(seq)
                run.unsettled.discard(seq)

    def worth_keeping(self, recent: int) -> set[str | None]:
        """The ``recent`` last runs with moves, and every run with a move left to undo.

        A run with an intent nothing resolved stays too: its file may have moved.
        """
        with_moves = [run_id for run_id, run in self.runs.items() if run.moved]
        pending = (run_id for run_id, run in self.runs.items() if run.unsettled or run.announced)
        keep: set[str | None] = {*with_moves[-recent:], *pending}
        return keep


def _run_of(line: str) -> str | None:
    """The run a line belongs to, keyed as the reads key it (see :func:`_fields`)."""
    try:
        record = state.parse_json(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict):
        return None
    if "moves" in record and "v" not in record:
        return _v1_run_id(line)
    # The reads take str() of any id, so a run read as "7" must be kept as "7":
    # keeping string ids only dropped such a run with its moves still to undo.
    return str(record["run"]) if "run" in record else None


def _seq(value: object) -> int:
    """A sequence number as written by cubby: a non-negative int, nothing else.

    Raises:
        ValueError: Anything else (a float, a bool, a string, a huge exponent).
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"not a sequence number: {value!r}")
    return value


#: One line's worth of journal, validated but not yet turned into objects:
#: ``(run, seq, op, source, destination)``, the two paths empty for a settlement.
_Fields = tuple[str, int, "MoveOp | Resolution", str, str, "Identity | None"]


def _fields(line: str) -> Iterator[_Fields]:
    """Yield the moves or settlements one line holds, as validated raw fields.

    Anything malformed yields nothing: a damaged line costs that line only. A
    version 1 line stops at its first malformed move. Building ``Path`` objects
    is most of the cost of reading, so it is left to :func:`_run_from`.
    """
    try:
        record = state.parse_json(line)
    except json.JSONDecodeError:
        return
    if not isinstance(record, dict):
        return
    try:
        if "moves" in record and "v" not in record:  # version 1: one line per run
            run_id = _v1_run_id(line)
            for seq, move in enumerate(record["moves"]):
                yield run_id, seq, "move", _path(move["from"]), _path(move["to"]), None
            return
        if record.get("v") != VERSION:
            return
        op = record["op"]
        if op in ("move", "dedupe"):
            yield (
                str(record["run"]),
                _seq(record["seq"]),
                op,
                _path(record["from"]),
                _path(record["to"]),
                _identity(record.get("id")),
            )
        elif op in ("restored", "gone"):
            yield str(record["run"]), _seq(record["seq"]), op, "", "", None
    except (KeyError, TypeError, ValueError):
        return


def _records(
    line: str,
) -> Iterator[tuple[str, int, str, str, str, Identity | None, MoveOp, bool | None]]:
    """What :meth:`Journal.unfinished` reads of a line.

    ``(run, seq, op, source, destination, ident, kind, is_dir)``: an ``intent``
    with its paths, identity, kind and whether the source was a folder (None when
    not recorded), or ``void``, ``move``, ``dedupe``, ``restored`` or
    ``gone`` (what resolves an intent) with the paths left empty. Anything
    malformed yields nothing, as in :func:`_fields`.
    """
    try:
        record = state.parse_json(line)
    except json.JSONDecodeError:
        return
    if not isinstance(record, dict) or record.get("v") != VERSION:
        return
    try:
        op = record["op"]
        if op == "intent":
            kind = record["kind"]
            if kind in ("move", "dedupe"):
                yield (
                    str(record["run"]),
                    _seq(record["seq"]),
                    "intent",
                    _path(record["from"]),
                    _path(record["to"]),
                    _identity(record.get("id")),
                    kind,
                    _is_dir(record.get("dir")),
                )
        elif op == "void":
            yield str(record["run"]), _seq(record["seq"]), "void", "", "", None, "move", None
    except (KeyError, TypeError, ValueError):
        return
    for run_id, seq, resolved, *_ in _fields(line):
        yield run_id, seq, resolved, "", "", None, "move", None


def _is_dir(value: object) -> bool | None:
    """The recorded kind of an intent's source, or None when absent or not a boolean."""
    return value if isinstance(value, bool) else None


def _identity(value: object) -> Identity | None:
    """A recorded identity, or None when absent or not what cubby writes."""
    if (
        isinstance(value, list)
        and len(value) == _IDENTITY_PARTS
        and all(type(part) is int for part in value)
        # Numbers are never negative, a time can be (a date before 1970).
        and all(part >= 0 for part in value[:3])
    ):
        return value[0], value[1], value[2], value[3]
    return None


#: Device, inode, size and modification time (see ``filesystem.Identity``).
_IDENTITY_PARTS = 4


def _path(value: object) -> str:
    """A path as written by cubby: a string.

    Raises:
        TypeError: Anything else, which ``Path()`` would refuse too.
    """
    if not isinstance(value, str):
        raise TypeError(f"not a path: {value!r}")
    return value
