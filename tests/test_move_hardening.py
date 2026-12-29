"""The last windows of a copying move: a name taken late, a rename that fails, a crash.

``test_cross_device_move.py`` pins the happy path and the recovery states; these tests
close what the review of the copying move left open: a file created at the destination
after the free check must never be overwritten, only another disk (EXDEV) may send a
folder to the copying path, the order of the flushes against the source delete is
observed, and the two crash points around the end of a folder move are recovered.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
from pathlib import Path

import pytest

from cubby.adapters import filesystem
from cubby.adapters.filesystem import identity, marker_path, move_no_clobber, partial_path
from cubby.adapters.journal import Entry, Intent, Journal
from cubby.app.recovery import recover
from cubby.app.undo import undo_run
from tests.helpers import aged_file


class Crash(BaseException):
    """Stands for a process killed at one point (not an Exception, so nothing catches it)."""


@pytest.fixture
def other_disk(monkeypatch):
    """Links and renames out of the ``in`` folder fail with EXDEV; the rest is real."""

    def guard(real):
        def call(src, dst, *args, **kwargs):
            if Path(os.fspath(src)).parent.name == "in":
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(src, dst, *args, **kwargs)

        return call

    monkeypatch.setattr("os.link", guard(os.link))
    monkeypatch.setattr("os.rename", guard(os.rename))


def _journal(tmp_path: Path) -> Journal:
    return Journal(tmp_path / "state" / "journal.jsonl")


def _listing(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def _album(root: Path) -> Path:
    (root / "sub").mkdir(parents=True)
    (root / "one.txt").write_text("1")
    (root / "sub" / "two.txt").write_text("2")
    return root


def _intent(source: Path, destination: Path) -> Intent:
    return Intent("r1", 0, "move", source, destination, identity(source))


def _planned(source: Path, destination: Path) -> Intent:
    return Intent("r1", 0, "move", source, destination, identity(source), is_dir=source.is_dir())


def _appear_when_marker_is_cleared(monkeypatch, destination: Path, make) -> None:
    """Run ``make`` the moment the copy is about to be placed, after the free check."""
    real = filesystem.discard_partial
    marker = marker_path(destination)

    def discard(path):
        real(path)
        if path == marker and not destination.exists():
            make()

    monkeypatch.setattr(filesystem, "discard_partial", discard)


# --- no clobber at the placement ---------------------------------------------


def test_a_file_created_after_the_free_check_is_never_overwritten(tmp_path, monkeypatch):
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    _appear_when_marker_is_cleared(
        monkeypatch, destination, lambda: destination.write_text("someone else's")
    )

    with pytest.raises(FileExistsError):
        filesystem._copy_move_file(source, destination)

    assert destination.read_text() == "someone else's"
    assert source.read_text() == "payload"
    assert _listing(destination.parent) == ["a.txt"]


def test_a_link_that_is_not_supported_falls_back_to_a_checked_rename(tmp_path, monkeypatch):
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()

    def no_links(*args, **kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr("os.link", no_links)

    filesystem._copy_move_file(source, destination)

    assert destination.read_text() == "payload"
    assert not source.exists()
    assert _listing(destination.parent) == ["a.txt"]


def test_without_links_a_name_taken_before_the_rename_still_fails(tmp_path, monkeypatch):
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    monkeypatch.setattr(
        "os.link", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EPERM, "no links"))
    )
    destination.write_text("someone else's")

    with pytest.raises(FileExistsError):
        filesystem._copy_move_file(source, destination)

    assert destination.read_text() == "someone else's"
    assert source.read_text() == "payload"


def test_a_partial_that_cannot_be_unlinked_after_the_link_changes_nothing(tmp_path, monkeypatch):
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    real_unlink = Path.unlink
    partial = partial_path(destination)

    def unlink(self, *args, **kwargs):
        if self == partial and destination.exists() and not getattr(unlink, "failed", False):
            unlink.failed = True  # type: ignore[attr-defined]
            raise PermissionError(errno.EACCES, "denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    with pytest.raises(PermissionError):
        filesystem._copy_move_file(source, destination)

    assert source.read_text() == "payload"
    assert _listing(destination.parent) == []  # no second name of the copy is left


def test_a_crash_between_the_link_and_the_unlink_of_the_partial_is_finished(tmp_path):
    # The state a kill leaves: the copy linked at its name, its partial name still
    # standing (a hard link to it), the mark placed, the source whole.
    journal = _journal(tmp_path)
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    journal.intend([_intent(source, destination)])
    shutil.copy2(source, partial_path(destination))
    marker_path(destination).touch()
    os.link(partial_path(destination), destination)

    assert recover(journal, full=True).moved == 1

    assert not source.exists()
    assert destination.read_text() == "payload"
    assert _listing(destination.parent) == ["a.txt"]


# --- folders: the placement is a rename --------------------------------------
#
# A directory cannot be hard-linked, and a portable no-replace rename does not exist.
# ``rename`` onto a non-empty directory fails by itself, so a folder that someone
# filled in the window is never overwritten; only a directory that is still EMPTY
# can be replaced (nothing in it is lost). That residual is in docs/THREAT-MODEL.md.


def test_a_folder_that_appears_with_content_in_the_window_is_not_overwritten(
    tmp_path, other_disk, monkeypatch
):
    source = _album(tmp_path / "in" / "album")
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()

    def theirs():
        destination.mkdir()
        (destination / "theirs.txt").write_text("keep")

    _appear_when_marker_is_cleared(monkeypatch, destination, theirs)

    with pytest.raises(OSError, match=r"[Nn]ot empty|exists"):
        move_no_clobber(source, destination)

    assert (destination / "theirs.txt").read_text() == "keep"
    assert (source / "sub" / "two.txt").read_text() == "2"
    assert _listing(destination.parent) == ["album"]


def test_an_empty_folder_that_appears_in_the_window_is_replaced_and_nothing_is_lost(
    tmp_path, other_disk, monkeypatch
):
    source = _album(tmp_path / "in" / "album")
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()
    _appear_when_marker_is_cleared(monkeypatch, destination, destination.mkdir)

    move_no_clobber(source, destination)

    assert (destination / "sub" / "two.txt").read_text() == "2"
    assert not source.exists()


# --- only EXDEV sends a folder to the copying path ---------------------------


def test_a_folder_rename_that_fails_for_another_reason_is_not_turned_into_a_copy(
    tmp_path, monkeypatch
):
    source = _album(tmp_path / "in" / "album")
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()

    def denied(src, dst, *args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    copies: list[object] = []
    monkeypatch.setattr("os.rename", denied)
    monkeypatch.setattr(shutil, "copytree", lambda *a, **k: copies.append(a))

    with pytest.raises(PermissionError):
        move_no_clobber(source, destination)

    assert copies == []
    assert _listing(destination.parent) == []
    assert (source / "one.txt").read_text() == "1"


def test_a_folder_rename_that_fails_with_exdev_is_copied(tmp_path, other_disk):
    source = _album(tmp_path / "in" / "album")
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()

    move_no_clobber(source, destination)

    assert (destination / "one.txt").read_text() == "1"
    assert not source.exists()


# --- the order of the flushes against the source delete ----------------------


def _observe(monkeypatch, parent: Path, source: Path) -> list[str]:
    """Record the flush of ``parent`` and of other files, and the first removal of ``source``."""
    events: list[str] = []
    real_fsync = os.fsync
    parent_id = (parent.stat().st_dev, parent.stat().st_ino)

    def fsync(fd):
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) == parent_id:
            events.append("fsync destination folder")
        elif stat.S_ISDIR(info.st_mode):
            events.append("fsync inner folder")
        else:
            events.append("fsync file")
        return real_fsync(fd)

    monkeypatch.setattr("os.fsync", fsync)
    return events


def test_the_destination_folder_is_flushed_before_a_file_source_is_deleted(
    tmp_path, other_disk, monkeypatch
):
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    events = _observe(monkeypatch, destination.parent, source)
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == source:
            events.append("delete source")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    move_no_clobber(source, destination)

    assert events == ["fsync file", "fsync destination folder", "delete source"]


def test_the_destination_folder_is_flushed_before_a_folder_source_is_removed(
    tmp_path, other_disk, monkeypatch
):
    source = _album(tmp_path / "in" / "album")
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()
    events = _observe(monkeypatch, destination.parent, source)
    real_rmtree = shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if Path(path) == source:
            events.append("delete source")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", rmtree)

    move_no_clobber(source, destination)

    assert events.count("fsync destination folder") == 1
    assert events.index("fsync destination folder") < events.index("delete source")
    # Every file and inner folder was flushed before the rename into place as well.
    assert events.index("fsync file") < events.index("fsync destination folder")
    assert events[-1] == "delete source"


# --- a crash at each end of the folder removal -------------------------------


def _crash_folder_move(tmp_path: Path, monkeypatch, *, where: str) -> tuple[Journal, Path, Path]:
    journal = _journal(tmp_path)
    source = _album(tmp_path / "in" / "album")
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()
    journal.intend([_intent(source, destination)])
    marker = marker_path(destination)
    real_rmtree, real_discard = shutil.rmtree, filesystem.discard_partial

    def rmtree(path, *args, **kwargs):
        if Path(path) == source and where == "before-source-removal":
            raise Crash
        return real_rmtree(path, *args, **kwargs)

    def discard(path):
        if path == marker and where == "before-marker-removal" and not source.exists():
            raise Crash
        return real_discard(path)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    monkeypatch.setattr(filesystem, "discard_partial", discard)
    with pytest.raises(Crash):
        move_no_clobber(source, destination)
    monkeypatch.undo()
    return journal, source, destination


def test_a_crash_after_the_copy_is_placed_and_before_the_source_removal_is_finished(
    tmp_path, other_disk, monkeypatch
):
    journal, source, destination = _crash_folder_move(
        tmp_path, monkeypatch, where="before-source-removal"
    )
    assert source.exists()
    assert marker_path(destination).exists()

    assert recover(journal, full=True).moved == 1

    assert not source.exists()
    assert _listing(destination.parent) == ["album"]
    assert (destination / "sub" / "two.txt").read_text() == "2"
    assert undo_run(journal).restored == 1
    assert (source / "one.txt").read_text() == "1"


def test_a_crash_after_the_source_removal_and_before_the_marker_removal_is_tidied(
    tmp_path, other_disk, monkeypatch
):
    journal, source, destination = _crash_folder_move(
        tmp_path, monkeypatch, where="before-marker-removal"
    )
    assert not source.exists()
    assert marker_path(destination).exists()

    assert recover(journal, full=True).moved == 1

    assert _listing(destination.parent) == ["album"]
    assert undo_run(journal).restored == 1
    assert (source / "sub" / "two.txt").read_text() == "2"


# --- an undo across disks cut by a crash (review finding L2) -----------------
#
# Undo is not journaled: its copying move leaves, at the watched folder, a partial
# or a placed copy with its mark, while the category copy is still whole. The next
# undo of the entry settles those leftovers instead of filing a duplicate "(1)".


def _pending(tmp_path: Path, name: str, *, folder: bool = False) -> tuple[Journal, Path, Path]:
    """A run that filed ``name`` from ``Downloads`` into a category; returns both paths."""
    journal = _journal(tmp_path)
    source = tmp_path / "Downloads" / name
    destination = tmp_path / "Documents" / name
    destination.parent.mkdir(parents=True)
    source.parent.mkdir()
    if folder:
        _album(destination)
    else:
        destination.write_text("payload")
    journal.intend([Intent("r1", 0, "move", source, destination, identity(destination))])
    journal.record(Entry("r1", 0, "move", source, destination, identity(destination)))
    return journal, source, destination


def test_an_undo_cut_after_the_copy_was_placed_is_finished_not_duplicated(tmp_path):
    journal, source, destination = _pending(tmp_path, "a.txt")
    shutil.copy2(destination, source)  # placed in the watched folder, mark standing
    marker_path(source).touch()
    shutil.copy2(destination, partial_path(source))  # a linked partial may stand too

    result = undo_run(journal)

    assert (result.restored, result.failed) == (1, [])
    assert _listing(source.parent) == ["a.txt"]
    assert source.read_text() == "payload"
    assert not destination.exists()


def test_an_undo_cut_after_a_folder_copy_was_placed_is_finished_not_duplicated(tmp_path):
    journal, source, destination = _pending(tmp_path, "album", folder=True)
    shutil.copytree(destination, source)
    marker_path(source).touch()

    result = undo_run(journal)

    assert result.restored == 1
    assert _listing(source.parent) == ["album"]
    assert (source / "sub" / "two.txt").read_text() == "2"
    assert not destination.exists()


def test_an_undo_cut_mid_copy_removes_the_partial_and_restores_under_the_name(tmp_path):
    journal, source, _ = _pending(tmp_path, "a.txt")
    partial_path(source).write_text("pay")  # half a file, no mark

    result = undo_run(journal)

    assert result.restored == 1
    assert _listing(source.parent) == ["a.txt"]
    assert source.read_text() == "payload"


def test_a_marked_look_alike_that_is_not_the_copy_is_kept_and_nothing_is_deleted(tmp_path):
    journal, source, _ = _pending(tmp_path, "a.txt")
    source.write_text("a different file with the same name")
    marker_path(source).touch()

    result = undo_run(journal)

    assert result.restored == 1
    assert source.read_text() == "a different file with the same name"
    assert (source.parent / "a (1).txt").read_text() == "payload"
    assert _listing(source.parent) == ["a (1).txt", "a.txt"]


# --- review of PR 64, second round --------------------------------------------


def test_a_stale_mark_never_vouches_for_a_foreign_file_that_took_the_name(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    intent = Intent("r1", 0, "move", source, destination, identity(source))
    journal.intend([intent])
    marker_path(destination).touch()  # the crash came between the mark and the link
    destination.write_text("someone else's much longer file")  # another program took the name
    source.unlink()  # the user deleted the file (after, so the two never share an inode number)

    result = recover(journal, full=True)

    assert (result.moved, result.withdrawn) == (0, 1)
    assert destination.read_text() == "someone else's much longer file"
    assert not marker_path(destination).exists()
    assert undo_run(journal).restored == 0


def test_a_mark_still_vouches_for_the_copy_a_finished_file_move_made(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    journal.intend([Intent("r1", 0, "move", source, destination, identity(source))])
    shutil.copy2(source, destination)  # what the copying move wrote
    marker_path(destination).touch()
    source.unlink()

    assert recover(journal, full=True).moved == 1
    assert _listing(destination.parent) == ["a.txt"]


def test_a_stale_mark_never_vouches_for_a_file_where_a_folder_was_moved(tmp_path):
    journal = _journal(tmp_path)
    source = _album(tmp_path / "in" / "album")
    destination = tmp_path / "Music" / "album"
    destination.parent.mkdir()
    journal.intend([Intent("r1", 0, "move", source, destination, identity(source))])
    marker_path(destination).touch()
    destination.write_text("a file, not the folder")
    shutil.rmtree(source)

    assert recover(journal, full=True).withdrawn == 1


def test_an_undo_cut_under_a_numbered_name_is_finished_by_the_next_undo(tmp_path):
    journal, source, destination = _pending(tmp_path, "a.txt")
    source.write_text("another file that owns the name")
    numbered = source.with_name("a (1).txt")
    shutil.copy2(destination, numbered)  # the first undo placed its copy here, then was cut
    marker_path(numbered).touch()
    shutil.copy2(destination, partial_path(numbered))

    result = undo_run(journal)

    assert (result.restored, result.failed) == (1, [])
    assert _listing(source.parent) == ["a (1).txt", "a.txt"]
    assert source.read_text() == "another file that owns the name"
    assert numbered.read_text() == "payload"
    assert not destination.exists()


def test_an_undo_cut_mid_copy_under_a_numbered_name_leaves_no_hidden_entry(tmp_path):
    journal, source, _ = _pending(tmp_path, "a.txt")
    source.write_text("another file that owns the name")
    numbered = source.with_name("a (1).txt")
    partial_path(numbered).write_text("pay")

    assert undo_run(journal).restored == 1
    assert _listing(source.parent) == ["a (1).txt", "a.txt"]
    assert numbered.read_text() == "payload"


def test_a_stale_mark_never_vouches_for_a_folder_where_a_file_was_moved(tmp_path):
    journal = _journal(tmp_path)
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    journal.intend([_planned(source, destination)])
    marker_path(destination).touch()
    _album(destination)  # a foreign folder took the name
    source.unlink()

    result = recover(journal, full=True)

    assert (result.moved, result.withdrawn) == (0, 1)
    assert (destination / "one.txt").read_text() == "1"
    assert undo_run(journal).restored == 0


def test_the_kind_of_a_planned_move_is_read_back_from_the_journal(tmp_path):
    journal = _journal(tmp_path)
    file_source = aged_file(tmp_path / "in", "a.txt", "payload")
    folder_source = _album(tmp_path / "in" / "album")
    journal.intend(
        [
            _planned(file_source, tmp_path / "Documents" / "a.txt"),
            Intent(
                "r1",
                1,
                "move",
                folder_source,
                tmp_path / "Music" / "album",
                identity(folder_source),
                is_dir=True,
            ),
            Intent("r1", 2, "move", file_source, tmp_path / "x", None),  # kind unknown
        ]
    )

    assert [i.is_dir for i in journal.unfinished()] == [False, True, None]
    lines = journal.path.read_text().splitlines()
    assert '"dir"' not in lines[2]  # an unknown kind is not written at all


def test_a_planned_move_knows_whether_it_moves_a_folder(tmp_path):
    folder = _album(tmp_path / "in" / "album")
    file = aged_file(tmp_path / "in", "a.txt", "payload")
    root = tmp_path

    plan_folder = filesystem.plan_move(folder, tmp_path / "Music", root=root)
    plan_file = filesystem.plan_move(file, tmp_path / "Documents", root=root)

    assert (plan_folder.is_dir, plan_file.is_dir) == (True, False)


def test_an_undo_cut_under_a_numbered_name_is_finished_when_the_original_name_was_freed(
    tmp_path,
):
    journal, source, destination = _pending(tmp_path, "a.txt")
    numbered = source.with_name("a (1).txt")
    shutil.copy2(destination, numbered)  # the first undo placed its copy here, then was cut
    marker_path(numbered).touch()
    shutil.copy2(destination, partial_path(numbered))
    assert not source.exists()  # the file that owned the name has since gone

    result = undo_run(journal)

    assert (result.restored, result.failed) == (1, [])
    assert _listing(source.parent) == ["a (1).txt"]
    assert numbered.read_text() == "payload"
    assert not destination.exists()


def test_a_free_original_name_does_not_let_an_unmarked_numbered_file_be_taken_for_the_copy(
    tmp_path,
):
    journal, source, destination = _pending(tmp_path, "a.txt")
    numbered = source.with_name("a (1).txt")
    numbered.write_text("payload")  # the user's own file, same bytes, no mark

    assert undo_run(journal).restored == 1

    assert source.read_text() == "payload"  # filed back under the free original name
    assert numbered.read_text() == "payload"
    assert not destination.exists()
    assert _listing(source.parent) == ["a (1).txt", "a.txt"]


@pytest.mark.parametrize("code", [errno.ENOSYS, errno.EINVAL])
def test_a_filesystem_that_answers_enosys_or_einval_to_a_link_falls_back(
    tmp_path, monkeypatch, code
):
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()

    def no_link(*_args, **_kwargs):
        raise OSError(code, "not supported here")

    monkeypatch.setattr("os.link", no_link)
    filesystem._copy_move_file(source, destination)

    assert destination.read_text() == "payload"
    assert not source.exists()
    assert _listing(destination.parent) == ["a.txt"]


def test_a_failing_cleanup_does_not_mask_the_error_nor_skip_the_mark(tmp_path, monkeypatch):
    source = aged_file(tmp_path / "in", "a.txt", "payload")
    destination = tmp_path / "Documents" / "a.txt"
    destination.parent.mkdir()
    partial = partial_path(destination)
    real_discard = filesystem.discard_partial

    def place(partial_arg, destination_arg):
        marker_path(destination_arg).touch()
        raise PermissionError(errno.EACCES, "the original error")

    def discard(path):
        if path == partial and partial.exists():
            raise OSError(errno.EIO, "cannot remove the partial")
        return real_discard(path)

    monkeypatch.setattr(filesystem, "_place", place)
    monkeypatch.setattr(filesystem, "discard_partial", discard)

    with pytest.raises(PermissionError) as raised:
        filesystem._copy_move_file(source, destination)

    assert any("cannot remove the partial" in note for note in raised.value.__notes__)
    assert not marker_path(destination).exists()
    assert source.read_text() == "payload"
