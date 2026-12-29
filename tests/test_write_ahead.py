"""The write-ahead journal: intents, their recovery, and what older readers make of them.

The crash itself is tested end to end in ``test_crash_window.py``. These tests
pin the mechanism: the order of the steps, the cost (one flush per group), every
state a crash can leave a file in, and that cubby 0.3 and 0.4 still read the
journal.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cubby.adapters import filesystem, state
from cubby.adapters import journal as journal_module
from cubby.adapters.filesystem import identity
from cubby.adapters.journal import Entry, Intent, Journal
from cubby.app import sorter as sorter_module
from cubby.app.recovery import recover
from cubby.app.sorter import GROUP_SIZE, Sorter
from cubby.app.undo import undo_run
from tests.helpers import aged_file, config_for
from tests.old_journals import journal_v030, journal_v040


def _journal(tmp_path: Path) -> Journal:
    return Journal(tmp_path / "state" / "journal.jsonl")


def _intent(tmp_path: Path, name: str, *, seq: int = 0, run: str = "r1", op="move") -> Intent:
    """An intent for ``tmp_path/name`` (which must exist) to ``tmp_path/Documents/name``."""
    source = tmp_path / name
    return Intent(run, seq, op, source, tmp_path / "Documents" / name, identity(source))


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.is_file())


# --- the order of the steps and the cost -----------------------------------


def test_intents_are_fsynced_before_the_first_move(tmp_path, monkeypatch):
    for index in range(5):
        aged_file(tmp_path / "in", f"f{index}.txt")
    events: list[str] = []
    real_fsync, real_move = os.fsync, filesystem.move_no_clobber

    def fsync(fd):
        events.append("fsync")
        real_fsync(fd)

    def move(src, dst):
        events.append("move")
        real_move(src, dst)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(filesystem, "move_no_clobber", move)
    Sorter(config_for(tmp_path / "in"), journal=_journal(tmp_path)).sort_once(apply=True)

    # One flush for the intents, then the moves; the journal is flushed no more
    # than the dir of a new state folder and the clean mark would need.
    assert events[0] == "fsync"
    assert events.index("move") > events.index("fsync")
    assert events.count("move") == 5
    assert events[: events.index("move")].count("fsync") <= 2  # intents (+ new folder)


def test_a_pass_flushes_once_per_group_of_moves(tmp_path, monkeypatch):
    count = GROUP_SIZE * 2 + 3
    for index in range(count):
        aged_file(tmp_path / "in", f"f{index:03d}.txt")
    groups: list[int] = []
    real = state.append_lines_durable

    def spy(path, lines):
        groups.append(len(lines))
        real(path, lines)

    monkeypatch.setattr(state, "append_lines_durable", spy)
    journal = _journal(tmp_path)
    Sorter(config_for(tmp_path / "in"), journal=journal).sort_once(apply=True)

    assert groups == [GROUP_SIZE, GROUP_SIZE, 3]
    assert sum(len(r.entries) for r in journal.runs()) == count


def test_a_slow_group_is_flushed_after_the_time_bound(tmp_path, monkeypatch):
    for index in range(4):
        aged_file(tmp_path / "in", f"f{index}.txt")
    clock = iter(range(1000))
    monkeypatch.setattr(sorter_module.time, "monotonic", lambda: next(clock) * 2.0)
    groups: list[int] = []
    real = state.append_lines_durable
    monkeypatch.setattr(
        state, "append_lines_durable", lambda p, lines: (groups.append(len(lines)), real(p, lines))
    )

    Sorter(config_for(tmp_path / "in"), journal=_journal(tmp_path)).sort_once(apply=True)

    assert groups
    assert max(groups) < 4  # no group waited for the whole folder


def test_intents_leave_the_ledger_and_outcomes_as_before(tmp_path):
    for name in ("a.txt", "b.txt"):
        aged_file(tmp_path / "in", name)

    outcomes = Sorter(config_for(tmp_path / "in"), journal=_journal(tmp_path)).sort_once(apply=True)

    assert [(o.name, o.error is None) for o in outcomes] == [("a.txt", True), ("b.txt", True)]
    assert _names(tmp_path / "in" / "Documents") == ["a.txt", "b.txt"]


# --- a group is planned without clashes -------------------------------------


def test_two_files_that_want_one_name_in_a_group_get_two_names(tmp_path):
    aged_file(tmp_path / "in", "a.txt", "first")
    (tmp_path / "in" / "sub").mkdir()
    # Same destination name from two sources: a renamed pair is the common case,
    # reproduced with the engine's own plan.
    reserved: dict[Path, Path] = {}
    first = filesystem.plan_move(
        tmp_path / "in" / "a.txt", tmp_path / "in" / "Documents", root=tmp_path, reserved=reserved
    )
    other = aged_file(tmp_path / "other", "a.txt", "second")
    second = filesystem.plan_move(
        other, tmp_path / "in" / "Documents", root=tmp_path, reserved=reserved
    )

    assert first.destination.name == "a.txt"
    assert second.destination.name == "a (1).txt"


def test_a_duplicate_of_a_file_planned_just_before_it_is_deleted(tmp_path):
    aged_file(tmp_path / "in", "a.txt", "same")
    aged_file(tmp_path / "in", "b.txt", "same")
    journal = _journal(tmp_path)
    config = config_for(tmp_path / "in", dedupe=True)
    reserved: dict[Path, Path] = {}
    a = filesystem.plan_move(
        tmp_path / "in" / "a.txt", tmp_path / "in" / "D", root=tmp_path / "in", dedupe=True,
        reserved=reserved, rename_to="x.txt",
    )  # fmt: skip
    b = filesystem.plan_move(
        tmp_path / "in" / "b.txt", tmp_path / "in" / "D", root=tmp_path / "in", dedupe=True,
        reserved=reserved, rename_to="x.txt",
    )  # fmt: skip
    assert (a.op, b.op) == ("move", "dedupe")
    assert b.destination == a.destination
    del journal, config


def test_a_name_taken_after_the_plan_is_replanned_and_announced_first(tmp_path):
    source = aged_file(tmp_path, "a.txt", "mine")
    folder = tmp_path / "Documents"
    plan = filesystem.plan_move(source, folder, root=tmp_path)
    (folder / "a.txt").write_text("someone else's")  # taken since the plan
    announced: list[filesystem.PlannedMove] = []

    moved = filesystem.move_into(
        source, folder, root=tmp_path, plan=plan, announce=announced.append
    )

    assert moved.destination == folder / "a (1).txt"
    assert [p.destination for p in announced] == [folder / "a (1).txt"]
    assert (folder / "a.txt").read_text() == "someone else's"


def test_a_replan_that_cannot_be_journaled_leaves_the_file_in_place(tmp_path):
    source = aged_file(tmp_path, "a.txt", "mine")
    folder = tmp_path / "Documents"
    plan = filesystem.plan_move(source, folder, root=tmp_path)
    (folder / "a.txt").write_text("other")

    def refuse(_):
        raise OSError(errno.ENOSPC, "No space left on device")

    with pytest.raises(OSError, match="No space"):
        filesystem.move_into(source, folder, root=tmp_path, plan=plan, announce=refuse)

    assert source.read_text() == "mine"


# --- every state a crash can leave -------------------------------------------


def test_a_moved_file_with_no_completion_is_recorded_and_undoable(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "x")
    intent = _intent(tmp_path, "a.txt")
    journal.intend([intent])
    (tmp_path / "Documents").mkdir()
    source.rename(intent.destination)  # the crash came here

    result = recover(journal, full=True)

    assert (result.moved, result.withdrawn, result.failed) == (1, 0, 0)
    assert undo_run(journal).restored == 1
    assert source.read_text() == "x"


def test_a_file_that_did_not_move_is_withdrawn_and_left_alone(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "x")
    journal.intend([_intent(tmp_path, "a.txt")])

    result = recover(journal, full=True)

    assert (result.moved, result.withdrawn) == (0, 1)
    assert source.read_text() == "x"
    assert journal.unfinished() == []
    assert undo_run(journal).restored == 0


def test_recovery_is_idempotent(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "x")
    intent = _intent(tmp_path, "a.txt")
    journal.intend([intent])
    (tmp_path / "Documents").mkdir()
    source.rename(intent.destination)

    recover(journal, full=True)
    again = recover(journal, full=True)

    assert (again.moved, again.withdrawn) == (0, 0)
    assert sum(len(r.entries) for r in journal.runs()) == 1


def test_a_move_cut_between_the_link_and_the_unlink_is_finished(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "x")
    intent = _intent(tmp_path, "a.txt")
    journal.intend([intent])
    (tmp_path / "Documents").mkdir()
    os.link(source, intent.destination)  # both names lead to the file

    result = recover(journal, full=True)

    assert result.moved == 1
    assert not source.exists()
    assert undo_run(journal).restored == 1
    assert source.read_text() == "x"
    assert not intent.destination.exists()


def test_another_file_at_the_destination_is_not_taken_for_the_moved_one(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "mine")
    journal.intend([_intent(tmp_path, "a.txt")])
    (tmp_path / "Documents").mkdir()
    (tmp_path / "Documents" / "a.txt").write_text("a stranger")

    result = recover(journal, full=True)

    assert (result.moved, result.withdrawn) == (0, 1)
    assert source.read_text() == "mine"
    assert (tmp_path / "Documents" / "a.txt").read_text() == "a stranger"


def test_a_file_gone_from_both_places_is_withdrawn(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "x")
    journal.intend([_intent(tmp_path, "a.txt")])
    source.unlink()

    assert recover(journal, full=True).withdrawn == 1


def test_a_copying_move_cut_after_the_delete_is_recognised_by_size_and_time(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "content")
    intent = _intent(tmp_path, "a.txt")
    journal.intend([intent])
    (tmp_path / "Documents").mkdir()
    # What shutil.move leaves across disks: a new inode, same bytes and time.
    intent.destination.write_text("content")
    stamp = source.stat().st_mtime_ns
    os.utime(intent.destination, ns=(stamp, stamp))
    source.unlink()

    assert recover(journal, full=True).moved == 1


def test_a_duplicate_deleted_before_the_crash_is_recorded_as_a_dedupe(tmp_path):
    journal = _journal(tmp_path)
    kept = aged_file(tmp_path / "Documents", "a.txt", "same")
    source = aged_file(tmp_path, "a.txt", "same")
    journal.intend([Intent("r1", 0, "dedupe", source, kept, identity(source))])
    source.unlink()  # the crash came after the delete

    assert recover(journal, full=True).moved == 1
    assert undo_run(journal).restored == 1
    assert source.read_text() == "same"
    assert kept.read_text() == "same"


def test_a_duplicate_still_in_place_is_not_deleted_or_recorded(tmp_path):
    journal = _journal(tmp_path)
    kept = aged_file(tmp_path / "Documents", "a.txt", "same")
    source = aged_file(tmp_path, "a.txt", "same")
    journal.intend([Intent("r1", 0, "dedupe", source, kept, identity(source))])

    assert recover(journal, full=True).withdrawn == 1
    assert source.exists()


def test_an_intent_with_no_readable_identity_is_never_taken_as_moved(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "x")
    intent = Intent("r1", 0, "move", source, tmp_path / "Documents" / "a.txt", None)
    journal.intend([intent])
    (tmp_path / "Documents").mkdir()
    source.rename(intent.destination)

    assert recover(journal, full=True).withdrawn == 1  # cannot tell: nothing is claimed


def test_one_unreadable_intent_does_not_stop_the_others(tmp_path, monkeypatch):
    journal = _journal(tmp_path)
    for name in ("a.txt", "b.txt"):
        aged_file(tmp_path, name)
    journal.intend([_intent(tmp_path, "a.txt", seq=0), _intent(tmp_path, "b.txt", seq=1)])
    real = journal_module.Journal.void
    calls = 0

    def flaky(self, run, seq):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(errno.EIO, "I/O error")
        real(self, run, seq)

    monkeypatch.setattr(journal_module.Journal, "void", flaky)
    messages: list[str] = []

    result = recover(journal, full=True, log=messages.append)

    assert (result.withdrawn, result.failed) == (1, 1)
    assert len(journal.unfinished()) == 1
    assert messages


def test_a_settled_intent_is_not_unfinished(tmp_path):
    journal = _journal(tmp_path)
    aged_file(tmp_path, "a.txt")
    journal.intend([_intent(tmp_path, "a.txt", seq=0), _intent(tmp_path, "a.txt", seq=1)])
    journal.void("r1", 0)
    journal.record(Entry("r1", 1, "move", tmp_path / "a.txt", tmp_path / "Documents" / "a.txt"))

    assert journal.unfinished() == []


def test_a_replanned_seq_is_unfinished_again(tmp_path):
    journal = _journal(tmp_path)
    aged_file(tmp_path, "a.txt")
    journal.intend([_intent(tmp_path, "a.txt")])
    journal.void("r1", 0)
    journal.intend([_intent(tmp_path, "a.txt")])

    assert [i.seq for i in journal.unfinished()] == [0]


# --- the sorter around the journal -------------------------------------------


def test_a_pass_recovers_what_the_last_one_left_before_moving_anything(tmp_path):
    source_dir = tmp_path / "in"
    journal = _journal(tmp_path)
    crashed = aged_file(source_dir, "old.txt", "old")
    intent = Intent(
        "crashed", 0, "move", crashed, source_dir / "Documents" / "old.txt", identity(crashed)
    )
    journal.intend([intent])
    (source_dir / "Documents").mkdir()
    crashed.rename(intent.destination)

    Sorter(config_for(source_dir), journal=journal).sort_once(apply=True)

    assert journal.run("crashed") is not None
    assert undo_run(journal, "crashed").restored == 1
    assert (source_dir / "old.txt").read_text() == "old"


def test_a_failed_move_withdraws_its_intent(tmp_path, monkeypatch):
    source_dir = tmp_path / "in"
    aged_file(source_dir, "a.txt")
    journal = _journal(tmp_path)

    def refuse(*_a, **_k):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(sorter_module, "move_into", refuse)
    outcomes = Sorter(config_for(source_dir), journal=journal).sort_once(apply=True)

    assert outcomes[0].error is not None
    assert journal.unfinished() == []


def test_a_journal_that_cannot_take_the_intents_does_not_stop_the_sort(tmp_path, monkeypatch):
    source_dir = tmp_path / "in"
    aged_file(source_dir, "a.txt")
    warnings: list[str] = []

    def refuse(_path, _lines):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(state, "append_lines_durable", refuse)
    sorter = Sorter(config_for(source_dir), journal=_journal(tmp_path), warn=warnings.append)

    outcomes = sorter.sort_once(apply=True)

    assert outcomes[0].error is None
    assert (source_dir / "Documents" / "a.txt").exists()


def test_a_clean_pass_marks_the_journal_and_the_next_one_reads_nothing_old(tmp_path):
    source_dir = tmp_path / "in"
    journal = _journal(tmp_path)
    aged_file(source_dir, "a.txt")
    Sorter(config_for(source_dir), journal=journal).sort_once(apply=True)

    assert journal.clean_offset() == journal.path.stat().st_size > 0
    assert journal.unfinished(journal.clean_offset()) == []


def test_a_stale_mark_is_ignored(tmp_path):
    journal = _journal(tmp_path)
    aged_file(tmp_path, "a.txt")
    journal.intend([_intent(tmp_path, "a.txt")])
    journal.mark_clean()
    journal.path.with_name("journal.jsonl.clean").write_text("999999 1\n")

    assert journal.clean_offset() == 0
    assert len(journal.unfinished(journal.clean_offset())) == 1


def test_an_intent_written_after_the_mark_is_found_from_the_mark(tmp_path):
    journal = _journal(tmp_path)
    aged_file(tmp_path, "a.txt")
    aged_file(tmp_path, "b.txt")
    journal.intend([_intent(tmp_path, "a.txt", seq=0)])
    journal.mark_clean()  # as if a.txt had been resolved before the mark
    journal.intend([_intent(tmp_path, "b.txt", seq=1)])

    found = journal.unfinished(journal.clean_offset())

    assert [i.source.name for i in found] == ["b.txt"]


def test_a_journal_without_intents_is_not_parsed_to_look_for_them(tmp_path, monkeypatch):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt")
    journal.record(Entry("r1", 0, "move", source, tmp_path / "Documents" / "a.txt"))

    def refuse(_line):
        raise AssertionError("a line without an intent was parsed")

    monkeypatch.setattr(state, "parse_json", refuse)

    assert journal.unfinished() == []


def test_completions_after_an_intent_are_still_read(tmp_path):
    journal = _journal(tmp_path)
    for name in ("a.txt", "b.txt"):
        aged_file(tmp_path, name)
    journal.intend([_intent(tmp_path, "a.txt", seq=0), _intent(tmp_path, "b.txt", seq=1)])
    journal.record(Entry("r1", 0, "move", tmp_path / "a.txt", tmp_path / "Documents" / "a.txt"))

    assert [i.source.name for i in journal.unfinished()] == ["b.txt"]


def test_new_lines_never_glue_onto_a_torn_last_line(tmp_path):
    path = tmp_path / "j.jsonl"
    path.write_text('{"v": 2, "run": "r", "se', encoding="utf-8")  # a crash mid-append

    state.append_lines_durable(path, ['{"ok": 1}'])

    assert state.read_lines(path)[-1] == '{"ok": 1}'


def test_a_compaction_keeps_a_run_with_an_unfinished_intent(tmp_path, monkeypatch):
    journal = _journal(tmp_path)
    aged_file(tmp_path, "a.txt")
    journal.intend([_intent(tmp_path, "a.txt", run="open")])
    for index in range(3):
        journal.intend([_intent(tmp_path, "a.txt", run=f"done{index}")])
        journal.void(f"done{index}", 0)
    monkeypatch.setattr(journal_module, "MAX_BYTES", 0)
    monkeypatch.setattr(journal_module, "KEEP_RUNS", 0)

    journal.compact()

    runs = {json.loads(line)["run"] for line in state.read_lines(journal.path)}
    assert runs == {"open"}


# --- older readers -------------------------------------------------------------


@pytest.mark.parametrize("old", [journal_v030, journal_v040], ids=["0.3.0", "0.4.0"])
def test_older_readers_ignore_intents_and_see_the_completed_moves(tmp_path, old):
    source_dir = tmp_path / "in"
    for name in ("a.txt", "b.txt", "c.txt"):
        aged_file(source_dir, name)
    path = tmp_path / "state" / "journal.jsonl"
    Sorter(config_for(source_dir), journal=Journal(path)).sort_once(apply=True)
    assert any('"op": "intent"' in line for line in state.read_lines(path))

    runs = old.Journal(path).runs()

    assert len(runs) == 1
    assert sorted(e.source.name for e in runs[0].entries) == ["a.txt", "b.txt", "c.txt"]
    assert {e.op for e in runs[0].entries} == {"move"}


@pytest.mark.parametrize("old", [journal_v030, journal_v040], ids=["0.3.0", "0.4.0"])
def test_an_older_undo_still_works_on_a_journal_with_intents_and_voids(tmp_path, old):
    path = tmp_path / "journal.jsonl"
    journal = Journal(path)
    source = aged_file(tmp_path, "a.txt", "x")
    destination = tmp_path / "Documents" / "a.txt"
    journal.intend([_intent(tmp_path, "a.txt", seq=0), _intent(tmp_path, "a.txt", seq=1)])
    journal.void("r1", 1)
    destination.parent.mkdir()
    source.rename(destination)
    journal.record(Entry("r1", 0, "move", source, destination, identity(destination)))

    run = old.Journal(path).last_pending_run()

    assert run is not None
    assert [e.seq for e in run.pending] == [0]


@pytest.mark.parametrize("old", [journal_v030, journal_v040], ids=["0.3.0", "0.4.0"])
def test_an_older_reader_does_not_choke_on_an_intent_only_run(tmp_path, old):
    path = tmp_path / "journal.jsonl"
    journal = Journal(path)
    aged_file(tmp_path, "a.txt")
    journal.intend([_intent(tmp_path, "a.txt")])

    assert old.Journal(path).runs() == []
    assert old.Journal(path).last_pending_run() is None


# --- model: whatever state a crash leaves, undo restores every moved file --------

STAGES = st.sampled_from(["untouched", "moved", "half-linked", "recorded", "gone"])


@settings(
    max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(stages=st.lists(STAGES, min_size=1, max_size=8), split=st.integers(0, 3))
def test_after_any_crash_undo_restores_exactly_the_files_that_moved(
    tmp_path_factory, stages, split
):
    root = tmp_path_factory.mktemp("model")
    journal = Journal(root / "state" / "journal.jsonl")
    sources = []
    intents = []
    for seq in range(len(stages)):
        source = aged_file(root, f"f{seq}.txt", f"content {seq}")
        sources.append(source)
        intents.append(_intent(root, source.name, seq=seq))
    # The intents reach the disk in groups, as the sorter writes them; a crash
    # leaves the files in any mix of states for the groups written.
    for start in range(0, len(intents), split + 1):
        journal.intend(intents[start : start + split + 1])
    (root / "Documents").mkdir()
    for intent, stage in zip(intents, stages, strict=True):
        match stage:
            case "moved" | "recorded":
                intent.source.rename(intent.destination)
            case "half-linked":
                os.link(intent.source, intent.destination)
            case "gone":
                intent.source.unlink()
        if stage == "recorded":
            journal.record(
                Entry(
                    "r1", intent.seq, "move", intent.source, intent.destination,
                    identity(intent.destination),
                )
            )  # fmt: skip

    result = undo_run(journal)

    arrived = [s for s in stages if s in ("moved", "half-linked", "recorded")]
    assert result.restored == len(arrived)
    for seq, stage in enumerate(stages):
        if stage != "gone":
            assert (root / f"f{seq}.txt").read_text() == f"content {seq}"
    assert not list((root / "Documents").glob("*"))
    assert journal.unfinished() == []
