"""The copying move (another disk) and the recovery of its crash states, in process.

``test_cross_device_crash.py`` kills a real process; these tests pin the pieces:
what the copy writes, in which order, what a failure leaves, and which states
recovery finishes or refuses to touch.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

import pytest

from cubby.adapters import filesystem
from cubby.adapters.filesystem import identity, marker_path, move_no_clobber, partial_path
from cubby.adapters.journal import Intent, Journal
from cubby.app.recovery import recover
from cubby.app.undo import undo_run
from tests.helpers import aged_file


@pytest.fixture
def other_disk(monkeypatch):
    """Every link and rename of a path fails with EXDEV, as across two disks."""

    def exdev(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr("os.link", exdev)
    monkeypatch.setattr("os.rename", exdev)


def _journal(tmp_path: Path) -> Journal:
    return Journal(tmp_path / "state" / "journal.jsonl")


def _listing(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


# --- the copy ----------------------------------------------------------------


def test_the_destination_is_written_under_a_partial_name_and_renamed_when_whole(
    tmp_path, other_disk, monkeypatch
):
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    partial = partial_path(destination)
    seen: list[tuple[str, bool]] = []
    real_replace, real_copy = os.replace, filesystem.shutil.copy2

    def copy(src, dst, **kwargs):
        seen.append(("copy", Path(dst) == partial))
        seen.append(("real name free", not destination.exists()))
        return real_copy(src, dst, **kwargs)

    def replace(src, dst):
        seen.append(("whole before rename", Path(src).read_text() == "payload"))
        seen.append(("source still there", source.exists()))
        return real_replace(src, dst)

    monkeypatch.setattr(filesystem.shutil, "copy2", copy)
    monkeypatch.setattr("os.replace", replace)

    move_no_clobber(source, destination)

    assert seen == [
        ("copy", True),
        ("real name free", True),
        ("whole before rename", True),
        ("source still there", True),
    ]
    assert destination.read_text() == "payload"
    assert not source.exists()
    assert _listing(destination.parent) == ["a.txt"]


def test_the_copy_and_its_folder_are_flushed_before_the_source_goes(
    tmp_path, other_disk, monkeypatch
):
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    events: list[str] = []
    real_fsync, real_unlink = os.fsync, Path.unlink

    def fsync(fd):
        events.append("fsync dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync file")
        return real_fsync(fd)

    def unlink(self, *args, **kwargs):
        events.append(f"unlink {self.name}")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr("os.fsync", fsync)
    monkeypatch.setattr(Path, "unlink", unlink)

    move_no_clobber(source, destination)

    gone = events.index("unlink a.txt")
    assert "fsync file" in events[:gone]
    assert "fsync dir" in events[:gone]
    assert events.index("fsync file") < events.index("fsync dir")
    assert events[gone + 1 :] == [e for e in events[gone + 1 :] if e.startswith("unlink .cubby")]


def test_a_failed_copy_leaves_the_source_and_no_partial(tmp_path, other_disk, monkeypatch):
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()

    def full_disk(src, dst, **kwargs):
        Path(dst).write_text("pay")
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(filesystem.shutil, "copy2", full_disk)

    with pytest.raises(OSError, match="No space"):
        move_no_clobber(source, destination)

    assert source.read_text() == "payload"
    assert _listing(destination.parent) == []


def test_a_name_taken_during_the_copy_is_refused_and_nothing_is_replaced(
    tmp_path, other_disk, monkeypatch
):
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    real_copy = filesystem.shutil.copy2

    def copy_then_a_newcomer(src, dst, **kwargs):
        result = real_copy(src, dst, **kwargs)
        destination.write_text("someone else's")
        return result

    monkeypatch.setattr(filesystem.shutil, "copy2", copy_then_a_newcomer)

    with pytest.raises(FileExistsError) as taken:
        move_no_clobber(source, destination)

    assert taken.value.errno == errno.EEXIST
    assert taken.value.strerror == "destination exists"
    assert taken.value.filename == str(destination)
    assert destination.read_text() == "someone else's"
    assert source.read_text() == "payload"
    assert _listing(destination.parent) == ["a.txt"]


def test_a_stale_partial_from_an_earlier_crash_is_replaced_not_reused(tmp_path, other_disk):
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    partial_path(destination).write_text("pay")

    move_no_clobber(source, destination)

    assert destination.read_text() == "payload"
    assert _listing(destination.parent) == ["a.txt"]


def test_the_partial_name_fits_whatever_the_destination_name(tmp_path):
    long_name = "x" * 250 + ".txt"
    partial = partial_path(tmp_path / long_name)

    assert partial.parent == tmp_path
    assert len(partial.name) < 40
    assert partial.name.startswith(".")
    assert partial != partial_path(tmp_path / "other.txt")
    assert len(partial.name) == len(".cubby-partial-") + 16
    assert marker_path(tmp_path / long_name).name == partial.name + ".placed"


def test_a_name_that_is_not_text_still_has_a_partial_name(tmp_path):
    odd = tmp_path / os.fsdecode(b"caf\xe9.txt")  # a byte no encoding of the name explains

    assert partial_path(odd).parent == tmp_path


def test_a_folder_is_copied_whole_beside_its_name_links_kept_and_the_source_removed(
    tmp_path, other_disk
):
    source = tmp_path / "album"
    (source / "sub").mkdir(parents=True)
    (source / "one.txt").write_text("1")
    (source / "sub" / "two.txt").write_text("2")
    (source / "link").symlink_to("one.txt")
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()

    move_no_clobber(source, destination)

    assert not source.exists()
    assert (destination / "sub" / "two.txt").read_text() == "2"
    assert (destination / "link").is_symlink()
    assert str((destination / "link").readlink()) == "one.txt"
    assert _listing(destination.parent) == ["album"]


def test_a_folder_copy_that_fails_leaves_the_source_and_no_partial_folder(
    tmp_path, other_disk, monkeypatch
):
    source = tmp_path / "album"
    source.mkdir()
    (source / "one.txt").write_text("1")
    (source / "two.txt").write_text("2")
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()
    real, calls = filesystem.shutil.copy2, []

    def second_fails(src, dst, **kwargs):
        calls.append(src)
        if len(calls) == 2:
            raise OSError(errno.EIO, "I/O error")
        return real(src, dst, **kwargs)

    monkeypatch.setattr(filesystem.shutil, "copy2", second_fails)

    with pytest.raises(OSError, match="I/O error"):
        move_no_clobber(source, destination)

    assert sorted(p.name for p in source.iterdir()) == ["one.txt", "two.txt"]
    assert _listing(destination.parent) == []


# --- recovery of what a crash leaves ----------------------------------------


def _intent(source: Path, destination: Path) -> Intent:
    return Intent("r1", 0, "move", source, destination, identity(source))


def test_recovery_removes_a_partial_whose_source_still_stands(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    partial_path(destination).write_text("pay")
    journal.intend([_intent(source, destination)])

    result = recover(journal, full=True)

    assert (result.moved, result.withdrawn) == (0, 1)
    assert _listing(destination.parent) == []
    assert source.read_text() == "payload"


def test_recovery_never_removes_a_partial_when_the_source_is_gone(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "payload")
    intent = _intent(source, tmp_path / "Documents" / "a.txt")
    intent.destination.parent.mkdir()
    partial_path(intent.destination).write_text("the only copy")
    journal.intend([intent])
    source.unlink()

    recover(journal, full=True)

    assert partial_path(intent.destination).read_text() == "the only copy"


def test_recovery_finishes_a_move_whose_copy_is_whole_and_undo_puts_it_back(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    destination.write_text("payload")  # the copy renamed into place, the source not yet deleted
    marker_path(destination).touch()
    journal.intend([_intent(source, destination)])

    assert recover(journal, full=True).moved == 1
    assert not source.exists()
    assert _listing(destination.parent) == ["a.txt"]
    assert undo_run(journal).restored == 1
    assert source.read_text() == "payload"
    assert not destination.exists()


def test_recovery_keeps_both_when_nothing_vouches_for_the_copy(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    destination.write_text("payload")  # same bytes, but no mark: a look-alike
    journal.intend([_intent(source, destination)])

    assert recover(journal, full=True).withdrawn == 1
    assert source.read_text() == "payload"
    assert destination.read_text() == "payload"


def test_a_move_that_completes_leaves_no_mark_and_a_failed_delete_changes_nothing(
    tmp_path, other_disk, monkeypatch
):
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    real_unlink = Path.unlink

    def refuse_the_source(self, *args, **kwargs):
        if self == source:
            raise OSError(errno.EACCES, "Permission denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_the_source)

    with pytest.raises(OSError, match="Permission denied"):
        move_no_clobber(source, destination)

    assert source.read_text() == "payload"
    assert _listing(destination.parent) == []


def test_recovery_keeps_a_source_the_destination_does_not_fully_hold(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "payload, then more")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    destination.write_text("payload")
    journal.intend([_intent(source, destination)])

    result = recover(journal, full=True)

    assert (result.moved, result.withdrawn) == (0, 1)
    assert source.read_text() == "payload, then more"
    assert destination.read_text() == "payload"


def test_recovery_keeps_a_source_edited_since_it_was_planned(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "payload")
    intent = _intent(source, tmp_path / "Documents" / "a.txt")
    intent.destination.parent.mkdir()
    intent.destination.write_text("payload")
    source.write_text("payload")  # same bytes, but not the file that was planned
    os.utime(source, ns=(1, 1))
    journal.intend([intent])

    assert recover(journal, full=True).withdrawn == 1
    assert source.exists()


def _tree(root: Path) -> None:
    (root / "sub").mkdir(parents=True)
    (root / "one.txt").write_text("1")
    (root / "sub" / "two.txt").write_text("2")


def test_recovery_finishes_a_folder_whose_source_was_half_removed(tmp_path):
    journal = _journal(tmp_path)
    source = tmp_path / "album"
    _tree(source)
    destination = tmp_path / "Music" / "album"
    _tree(destination)
    marker_path(destination).touch()
    intent = _intent(source, destination)
    journal.intend([intent])
    (source / "one.txt").unlink()  # rmtree got this far

    assert recover(journal, full=True).moved == 1
    assert not source.exists()
    assert undo_run(journal).restored == 1
    assert (source / "sub" / "two.txt").read_text() == "2"
    assert (source / "one.txt").read_text() == "1"


def test_recovery_keeps_a_folder_whose_file_the_copy_lacks_or_changed(tmp_path):
    journal = _journal(tmp_path)
    source = tmp_path / "album"
    _tree(source)
    destination = tmp_path / "Music" / "album"
    _tree(destination)
    marker_path(destination).touch()
    (destination / "sub" / "two.txt").write_text("changed")
    journal.intend([_intent(source, destination)])

    assert recover(journal, full=True).withdrawn == 1
    assert (source / "sub" / "two.txt").read_text() == "2"


def test_a_link_is_moved_across_disks_as_a_link(tmp_path, other_disk):
    target = aged_file(tmp_path, "target.txt", "t")
    link = tmp_path / "link"
    link.symlink_to(target)
    destination = tmp_path / "Documents" / "link"
    destination.parent.mkdir()

    move_no_clobber(link, destination)

    assert destination.is_symlink()
    assert not link.is_symlink()
    assert target.read_text() == "t"


def test_recovery_compares_links_by_their_targets(tmp_path):
    for target, expected in (("one.txt", "moved"), ("other.txt", "withdrawn")):
        root = tmp_path / expected
        journal = _journal(root)
        source = root / "album"
        _tree(source)
        (source / "link").symlink_to("one.txt")
        destination = root / "Music" / "album"
        _tree(destination)
        (destination / "link").symlink_to(target)
        marker_path(destination).touch()
        journal.intend([_intent(source, destination)])

        result = recover(journal, full=True)

        assert getattr(result, expected) == 1, target
        assert source.exists() == (expected == "withdrawn")


def test_recovery_keeps_a_folder_whose_copy_is_not_a_folder(tmp_path):
    journal = _journal(tmp_path)
    source = tmp_path / "album"
    _tree(source)
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()
    destination.write_text("a file where the folder's copy should be")
    marker_path(destination).touch()
    journal.intend([_intent(source, destination)])

    assert recover(journal, full=True).withdrawn == 1
    assert (source / "one.txt").exists()


def test_recovery_keeps_a_folder_whose_subfolder_is_a_file_in_the_copy(tmp_path):
    journal = _journal(tmp_path)
    source = tmp_path / "album"
    _tree(source)
    destination = tmp_path / "Music" / "album"
    destination.mkdir(parents=True)
    (destination / "one.txt").write_text("1")
    (destination / "sub").write_text("a file, not the subfolder")
    marker_path(destination).touch()
    journal.intend([_intent(source, destination)])

    assert recover(journal, full=True).withdrawn == 1
    assert (source / "sub" / "two.txt").exists()


def test_recovery_keeps_a_source_it_has_no_identity_for(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    destination.write_text("payload")
    marker_path(destination).touch()
    journal.intend([Intent("r1", 0, "move", source, destination, None)])

    assert recover(journal, full=True).withdrawn == 1
    assert source.exists()


def test_recovery_keeps_a_file_whose_copy_is_a_folder(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path, "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.mkdir(parents=True)
    marker_path(destination).touch()
    journal.intend([_intent(source, destination)])

    assert recover(journal, full=True).withdrawn == 1
    assert source.exists()


def test_recovery_keeps_a_folder_when_its_copy_is_missing(tmp_path):
    journal = _journal(tmp_path)
    source = tmp_path / "album"
    _tree(source)
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()
    marker_path(destination).touch()
    journal.intend([_intent(source, destination)])

    assert recover(journal, full=True).withdrawn == 1
    assert _listing(destination.parent) == []
    assert (source / "one.txt").exists()
