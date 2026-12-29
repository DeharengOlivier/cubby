"""Filesystem adapter: candidate discovery, eligibility and safe moves."""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import os
import shutil
import stat
import time
from collections.abc import Callable, Container, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..domain.category import Settings
from ..domain.duration import format_duration
from ..domain.file_ref import FileRef
from ..domain.naming import safe_component
from .extraction import ConverterFailure, extract

#: Told which file's extraction broke, and how.
ExtractionFailureHandler = Callable[[Path, tuple[ConverterFailure, ...]], None]


def build_ref(
    path: Path,
    max_bytes: int = 4000,
    *,
    on_extraction_failure: ExtractionFailureHandler | None = None,
) -> FileRef:
    """Wrap a real path as a FileRef, wiring extraction as the read_text port.

    ``on_extraction_failure`` hears of every converter that broke on the file.
    The domain still sees only the text, so the engine's fallback to name and
    type rules is unchanged; the FileRef reads the text once, so a file is
    reported once.
    """
    ext = path.suffix.lower().lstrip(".")
    is_file = path.is_file()

    def read_text() -> str:
        if not is_file:
            return ""
        result = extract(path, ext, max_bytes)
        if result.failures and on_extraction_failure is not None:
            on_extraction_failure(path, result.failures)
        return result.text

    return FileRef(name=path.name, stem=path.stem, ext=ext, is_file=is_file, read_text=read_text)


def ignored_by(name: str, patterns: tuple[str, ...]) -> str | None:
    """The first ``ignore`` pattern matching ``name`` (case-insensitive), if any."""
    lowered = name.lower()
    return next((p for p in patterns if fnmatch.fnmatchcase(lowered, p.lower())), None)


def candidate_skip_reason(path: Path, settings: Settings, managed: frozenset[str]) -> str | None:
    """Why cubby never considers ``path`` for sorting, or None if it does.

    Hidden entries, the ``_Unsorted`` folder and every managed category folder
    are skipped so a sorted file is never picked up again on the next run;
    names matching an ``ignore`` pattern are the user's to keep.
    """
    if path.name.startswith("."):
        return "hidden file"
    if path.name in managed or path.name == settings.unsorted_dir:
        if os.path.lexists(path) and not path.is_dir():
            return "a file with the name of a folder cubby files into: rename or move it"
        return "a folder cubby files into"
    if pattern := ignored_by(path.name, settings.ignore):
        return f"ignored by pattern {pattern!r}"
    return None


def iter_candidates(settings: Settings, managed: frozenset[str] = frozenset()) -> Iterator[Path]:
    """Yield top-level entries in the source folder that cubby may sort."""
    source = settings.source
    if not source.is_dir():
        return
    # The listing is held whole to be sorted: names, in the order their paths
    # sort in, and each path made when its turn comes. A Path and its cached
    # text cost about 490 bytes a file, its name about 70 (docs/PERFORMANCE.md).
    for name in sorted(child.name for child in source.iterdir()):
        entry = source / name
        if candidate_skip_reason(entry, settings, managed) is None:
            yield entry


def blocked_folders(settings: Settings, managed: frozenset[str]) -> list[str]:
    """Names of the source folder where a folder cubby files into is, but not as a folder.

    Every file bound for such a folder fails to move until the entry is renamed
    or moved, so previews name it before a run fails on it.
    """
    names = sorted({*managed, settings.unsorted_dir})
    return [
        name
        for name in names
        if os.path.lexists(settings.source / name) and not (settings.source / name).is_dir()
    ]


def not_yet_reason(
    path: Path, settings: Settings, now: float | None = None, *, ignore_age: bool = False
) -> str | None:
    """Why ``path`` is not settled enough to move yet, or None if it is.

    A file is settled when it is not an in-progress download and its most
    recent change is older than ``settings.delay`` (so a file still being
    written is left alone). ``ignore_age`` keeps only the in-progress rule, for
    a plan of the folder as it will be once everything has settled.
    """
    ext = path.suffix.lower().lstrip(".")
    if ext in settings.skip_ext:
        return f"download in progress (.{ext})"
    if ignore_age:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        return f"cannot be read ({exc.strerror or exc})"
    now = time.time() if now is None else now
    if (now - mtime) < settings.delay:
        return f"too recent: moves once it is {format_duration(settings.delay)} old"
    return None


def resolve_inside(root: Path, destination: Path) -> Path:
    """Return ``destination`` resolved, or raise if it escapes ``root``.

    The last barrier before a write: every caller has already been checked, and
    this is here for the one that has not been thought of yet. Both sides are
    resolved so a symlinked root (``/tmp`` on macOS) compares correctly.

    Raises:
        ValueError: ``destination`` is not inside ``root``.
    """
    resolved_root = Path(root).resolve()
    resolved = Path(destination).resolve()
    if resolved != resolved_root and not resolved.is_relative_to(resolved_root):
        raise ValueError(
            f"refusing to write outside the watched folder: {destination} is not inside {root}."
        )
    return resolved


def unique_destination(dest_dir: Path, name: str, reserved: Container[Path] = ()) -> Path:
    """Pick a non-clobbering path inside ``dest_dir`` for ``name``.

    If ``name`` already exists, insert `` (1)``, `` (2)`` ... before the suffix.
    A path in ``reserved`` counts as taken: a destination a plan has given out
    to a file that has not moved yet.
    """
    candidate = dest_dir / name
    if not _taken(candidate) and candidate not in reserved:
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        candidate = dest_dir / f"{stem} ({counter}){suffix}"
        if not _taken(candidate) and candidate not in reserved:
            return candidate
        counter += 1


def _taken(path: Path) -> bool:
    """True if ``path`` names anything, a dangling symlink included."""
    return path.exists() or path.is_symlink()


def _digest(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def files_identical(a: Path, b: Path) -> bool:
    """True if both are regular files (not symlinks) with the same size and content.

    A symlink is never a copy: deleting a file as the "duplicate" of a link
    could delete the very file the link points to. A file that cannot be read
    is never identical to anything.
    """
    try:
        info_a, info_b = a.lstat(), b.lstat()
    except OSError:
        return False
    if not (stat.S_ISREG(info_a.st_mode) and stat.S_ISREG(info_b.st_mode)):
        return False
    if info_a.st_size != info_b.st_size:
        return False
    digest = _digest(a)
    return digest is not None and digest == _digest(b)


@dataclass(frozen=True)
class Moved:
    """What :func:`move_into` did: moved ``path`` to ``destination``, or, for
    ``dedupe``, deleted it because ``destination`` already held the same bytes."""

    destination: Path
    op: Literal["move", "dedupe"]
    ident: Identity | None = None  # of ``destination`` right after, when it could be read


#: What tells the file a run moved from any other: device, inode, size and
#: modification time (ns). A rename keeps all four. The inode alone is not
#: enough: ext4 hands a freed inode number to the next file created (measured),
#: so a file deleted and replaced under the same name can have the same one.
#: An edit changes the size or the time, and counts as another file too.
#:
#: A folder (or a macOS bundle) cannot use its own size and time: they change
#: whenever something inside does, which Finder does just by opening it. Its
#: inode is not enough either, since a folder deleted and made again can get
#: the same one (measured on ext4), and so can its subfolders. Instead of size
#: and time, a folder records the inode and time of one file inside it, its
#: witness: the folder is the same while that file is still in it, unchanged.
#: A folder with no file near its top (``_WITNESS_DEPTH``) records 0 and its
#: own time.
#:
#: The limit: a folder deleted and made again within the same tick of the
#: file system's clock as its witness was written can match on every field:
#: the inodes come back, and the file time is coarser than a nanosecond (about
#: 1 ms on ext4, where 45% to 58% of immediate re-creations matched, measured;
#: FAT32 and HFS+ keep whole seconds, not measured here). A person re-creating
#: a folder by hand is slower than 1 ms, not always than a second on such a
#: drive. The tests of re-creation set the new file's time apart.
Identity = tuple[int, int, int, int]


def identity(path: Path) -> Identity | None:
    """``path``'s identity (not following a symlink), or None if it cannot be read."""
    try:
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            witness = _witness(path)
            if witness is None:
                return info.st_dev, info.st_ino, 0, info.st_mtime_ns
            return info.st_dev, info.st_ino, witness.st_ino, witness.st_mtime_ns
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


#: How deep, and through how many entries, a folder's witness is looked for.
_WITNESS_DEPTH = 3
_WITNESS_SCAN = 10_000


def _files_near_top(folder: Path) -> Iterator[os.stat_result]:
    """The files of ``folder``, level by level and by name within a folder,
    down to ``_WITNESS_DEPTH`` levels and ``_WITNESS_SCAN`` entries. Hidden
    entries (``.DS_Store``, which Finder rewrites) are left out, and so is a
    subfolder that cannot be listed.

    Raises:
        OSError: ``folder`` itself could not be listed.
    """
    level, scanned = [folder], 0
    for _ in range(_WITNESS_DEPTH):
        below: list[Path] = []
        for current in level:
            try:
                with os.scandir(current) as found:
                    entries = sorted(
                        (entry for entry in found if not entry.name.startswith(".")),
                        key=lambda entry: entry.name,
                    )
            except OSError:
                if current == folder:
                    raise
                continue  # an unreadable subfolder: the files elsewhere still count
            for entry in entries:
                scanned += 1
                if scanned > _WITNESS_SCAN:
                    return
                if entry.is_file(follow_symlinks=False):
                    yield entry.stat(follow_symlinks=False)
                elif entry.is_dir(follow_symlinks=False):
                    below.append(Path(entry.path))
        level = below


def _witness(folder: Path) -> os.stat_result | None:
    """The file that stands for ``folder``: the first near its top, else None.

    Raises:
        OSError: The folder could not be listed.
    """
    return next(_files_near_top(folder), None)


def same_file(path: Path, recorded: Identity) -> bool:
    """Whether ``path`` is still the file or folder recorded as ``recorded``.

    The device number is left out: macOS numbers an external drive anew each
    time it is mounted, while the path already pins the volume.

    Raises:
        OSError: ``path`` could not be read.
    """
    info = path.lstat()
    if info.st_ino != recorded[1]:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return (info.st_size, info.st_mtime_ns) == recorded[2:]
    if recorded[2] == 0:  # no file near its top when it was moved
        return info.st_mtime_ns == recorded[3]
    return any((found.st_ino, found.st_mtime_ns) == recorded[2:] for found in _files_near_top(path))


#: How many times a name may be taken under us before the move gives up.
_MAX_NAME_RACES = 100

#: Errors after which a hard link cannot be the way to move a file.
_NO_LINK = frozenset(
    {
        errno.EXDEV,
        errno.EPERM,
        errno.EMLINK,
        errno.ENOTSUP,
        errno.EOPNOTSUPP,
        errno.ENOSYS,
        errno.EINVAL,
    }
)


def _moved_after_all(source: Path, destination: Path) -> bool:
    """After a failed delete of ``source``: is the file only at ``destination`` now?

    True when the old name is gone (a network filesystem can report a delete
    that happened as failed) or holds another file. False while both names
    lead to our file.

    Raises:
        OSError: Either name cannot be examined, so nothing can be concluded.
    """
    try:
        old = source.lstat()
    except FileNotFoundError:
        return True
    new = destination.lstat()
    return (old.st_dev, old.st_ino) != (new.st_dev, new.st_ino)


def move_no_clobber(source: Path, destination: Path) -> None:
    """Move ``source`` to ``destination``, failing rather than replacing a file.

    ``os.rename`` silently replaces an existing destination on POSIX, so a file
    that appeared there between choosing the name and moving would be lost. For
    a regular file on the same filesystem, a hard link is created first: that
    fails atomically if the name is taken, and only then is the source removed.
    Elsewhere (a folder, another filesystem) the destination is checked just
    before a copying move; the window is small and cubby holds its lock.

    Raises:
        FileExistsError: ``destination`` already exists.
        OSError: The move failed; ``source`` is still in place.
    """
    if source.is_file() and not source.is_symlink():
        try:
            os.link(source, destination)
        except OSError as exc:
            if exc.errno not in _NO_LINK:
                raise
        else:
            try:
                source.unlink()
            except OSError as exc:
                try:
                    if _moved_after_all(source, destination):
                        return  # ours is at the destination, under its only name
                except OSError as check:
                    # Cannot tell whether one name or two are left: fail loudly
                    # and touch nothing, rather than guess and remove a name.
                    exc.add_note(f"and the move could not be checked ({check})")
                    raise exc from None
                # Left alone, the new link would be a second name for the file:
                # a retried undo would restore it again as "name (1)". A move
                # that fails must change nothing.
                try:
                    destination.unlink()
                except OSError as cleanup:
                    exc.add_note(f"{destination} could not be removed either ({cleanup})")
                raise
            return
    _move_by_copy_or_rename(source, destination)


def _move_by_copy_or_rename(source: Path, destination: Path) -> None:
    """Move what a hard link cannot: a folder, or a file bound for another disk.

    Raises:
        FileExistsError: ``destination`` already exists.
        OSError: The move failed; ``source`` is still in place.
    """
    if _taken(destination):
        raise FileExistsError(errno.EEXIST, "destination exists", str(destination))
    if source.is_symlink() or not (source.is_file() or source.is_dir()):
        shutil.move(str(source), str(destination))  # a link or special file: no partial copy
    elif source.is_dir():
        _move_folder(source, destination)
    else:
        _copy_move_file(source, destination)


def partial_path(destination: Path) -> Path:
    """Where a copying move writes before ``destination`` exists.

    A hidden name of fixed length (so a long ``destination`` name cannot make it
    too long), in the destination's own folder (so the final rename stays on one
    disk and is atomic). It depends on ``destination`` alone, which lets
    recovery find the leftover of a move it knows only by its intent.
    """
    tag = hashlib.sha256(destination.name.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return destination.with_name(f".cubby-partial-{tag}")


def marker_path(destination: Path) -> Path:
    """The mark a copying move leaves from just before its copy is renamed into place.

    While it stands beside ``destination``, what is at ``destination`` is the copy
    this move made, not a look-alike that appeared there: recovery may then finish
    the move (see ``app.recovery``). It is removed once the source is gone.
    """
    return partial_path(destination).with_name(partial_path(destination).name + ".placed")


def discard_partial(path: Path) -> None:
    """Remove a partial copy, whether a file or a folder; absent is fine.

    Raises:
        OSError: It exists and could not be removed.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def _fsync_path(path: Path) -> None:
    """Flush a file, or a folder's entries, to disk (folders only where POSIX allows)."""
    if os.name != "posix" and path.is_dir():
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy_and_sync(source: str, destination: str) -> str:
    shutil.copy2(source, destination, follow_symlinks=False)
    if not Path(destination).is_symlink():
        _fsync_path(Path(destination))
    return destination


def _place(partial: Path, destination: Path) -> None:
    """Put the finished copy at its real name, which must still be free.

    A file is hard-linked into place and the partial name then removed: the link
    fails atomically if anything, a file made by someone else after the check
    below included, already stands at the name, so it is never overwritten. A
    folder cannot be linked and no portable rename refuses an existing name, so it
    is renamed: that fails by itself on a non-empty folder, and replaces only an
    empty one created in the window (nothing in it is lost; see the threat model).

    Raises:
        FileExistsError: ``destination`` was taken while the copy was written.
        OSError: The placement failed; ``destination`` is as it was.
    """
    if _taken(destination):
        raise FileExistsError(errno.EEXIST, "destination exists", str(destination))
    marker = marker_path(destination)
    discard_partial(marker)
    marker.touch()  # not flushed itself: the flush below covers it, and a lost mark only
    if partial.is_dir() and not partial.is_symlink():  # makes recovery keep both copies
        partial.replace(destination)
    else:
        _link_into_place(partial, destination)
    _fsync_path(destination.parent)  # the rename is on disk before the source can go


def _link_into_place(partial: Path, destination: Path) -> None:
    """Give a copied file its real name without ever replacing a file there.

    Raises:
        FileExistsError: ``destination`` exists.
        OSError: The placement failed; ``destination`` is as it was.
    """
    try:
        os.link(partial, destination)
    except OSError as exc:
        if exc.errno not in _NO_LINK:
            raise  # EEXIST (a name taken late) included
        # No hard links here (a share, a filesystem without them): a checked rename,
        # whose window is small and which cubby's lock keeps to other programs.
        if _taken(destination):
            raise FileExistsError(errno.EEXIST, "destination exists", str(destination)) from None
        partial.replace(destination)
        return
    try:
        partial.unlink()
    except OSError as exc:
        # Left alone the copy would have two names; the move must change nothing.
        try:
            destination.unlink()
        except OSError as cleanup:
            exc.add_note(f"{destination} could not be removed either ({cleanup})")
        raise


def _discard_after_failure(error: BaseException, *leftovers: Path) -> None:
    """Remove what a failed copying move left, without hiding ``error``.

    Every leftover is tried even if an earlier one cannot be removed, and a
    removal that fails is added to ``error`` as a note: the error that ended the
    move stays the one the caller sees.
    """
    for leftover in leftovers:
        try:
            discard_partial(leftover)
        except OSError as cleanup:
            error.add_note(f"{leftover} could not be removed either ({cleanup})")


def _copy_move_file(source: Path, destination: Path) -> None:
    """Move a file across disks: write beside the destination, flush, rename, delete.

    The real name never holds less than the whole file, and the source goes
    last, so a crash leaves the source whole and at worst an orphan partial
    that recovery removes (see ``app.recovery``).
    """
    partial = partial_path(destination)
    discard_partial(partial)  # the leftover of an earlier crash, never ours to keep
    try:
        _copy_and_sync(str(source), str(partial))
        _place(partial, destination)
    except BaseException as exc:
        _discard_after_failure(exc, partial, marker_path(destination))
        raise
    try:
        source.unlink()
    except OSError as exc:
        # The move failed: it must change nothing, so the copy goes (it is the
        # same bytes, and the source is still here).
        try:
            destination.unlink()
            discard_partial(marker_path(destination))
        except OSError as cleanup:
            exc.add_note(f"{destination} could not be removed either ({cleanup})")
        raise
    discard_partial(marker_path(destination))


def _move_folder(source: Path, destination: Path) -> None:
    """Move a folder: a rename on one disk, else the same idea as a file, per tree.

    The tree is copied to a partial folder beside the destination, every file
    and folder flushed, and renamed into place in one step; the source tree is
    removed last. A crash leaves the source whole or, once the copy has been
    renamed, the whole tree at the destination and a source being removed:
    recovery finishes that removal after checking each source file is in the copy.
    """
    try:
        source.rename(destination)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise  # a permission, a missing parent: not "another disk", and no copy will fix it
    else:
        return
    partial = partial_path(destination)
    discard_partial(partial)
    try:
        shutil.copytree(source, partial, symlinks=True, copy_function=_copy_and_sync)
        for folder, _, _ in os.walk(partial):
            _fsync_path(Path(folder))
        _place(partial, destination)
    except BaseException as exc:
        _discard_after_failure(exc, partial, marker_path(destination))
        raise
    shutil.rmtree(source)
    discard_partial(marker_path(destination))


def _make_folder(folder: Path, root: Path) -> None:
    """Create ``folder`` and its parents under ``root``.

    Raises:
        OSError: A file stands where a folder must go (named, with the remedy),
            or the folder could not be created.
    """
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except (FileExistsError, NotADirectoryError) as exc:
        try:
            blocker = file_in_the_way(folder, root)
        except OSError:
            raise exc from None  # the search failed: the real error is the useful one
        if blocker is None:
            raise
        error = type(exc)(exc.errno, in_the_way(blocker, root), str(blocker))
        setattr(error, "names_its_file", True)  # noqa: B010 - an attribute OSError lacks; see describe_error
        raise error from exc


def in_the_way(blocker: Path, root: Path) -> str:
    """What to tell the user about ``blocker``, a file where a folder must go."""
    try:
        shown = blocker.relative_to(root).as_posix()
    except ValueError:
        shown = str(blocker)
    return f"a file named {shown} is in the way of the folder cubby sorts into; rename or move it"


def file_in_the_way(folder: Path, root: Path) -> Path | None:
    """The highest non-folder on the way from ``root`` down to ``folder``, if any."""
    blocker = None
    for path in [folder, *folder.parents]:
        if path in (root, path.parent):
            break
        # lexists: a dangling symlink is in the way too.
        if os.path.lexists(path) and not path.is_dir():
            blocker = path
    return blocker


def duplicate_in(path: Path, folder: Path, name: str) -> Path | None:
    """``folder / name`` when it holds the same bytes as ``path``, else None."""
    same_name = folder / name
    if same_name.exists() and files_identical(path, same_name):
        return same_name
    return None


@dataclass(frozen=True)
class PlannedMove:
    """Where :func:`plan_move` will put a file, decided before anything moves.

    The journal records this before the move, so a crash between the move and
    its journal line leaves a way back. ``folder`` and ``name`` are kept to
    plan again when the destination is taken in the meantime.
    """

    source: Path
    destination: Path
    op: Literal["move", "dedupe"]
    folder: Path
    name: str
    source_ident: Identity | None  # of ``source`` before the move, for recovery
    is_dir: bool | None = None  # whether ``source`` is a folder, for recovery


def _is_folder(path: Path) -> bool | None:
    """Whether ``path`` is a folder (a link is not), or None when it cannot be told."""
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return None


def plan_move(
    path: Path,
    category_dir: Path,
    *,
    root: Path,
    dedupe: bool = False,
    rename_to: str | None = None,
    reserved: dict[Path, Path] | None = None,
) -> PlannedMove:
    """Decide where :func:`execute_move` will put ``path``, and prepare the folder.

    The rules are those of :func:`move_into`. ``reserved`` maps each destination
    already planned for a file that has not moved yet to that file, so a group of
    plans never gives one name twice, and a duplicate of a file planned just
    before it is still deleted as such. It is updated with this plan.

    Raises:
        ValueError: The destination or the new name would escape ``root``.
        OSError: The folder could not be made.
    """
    taken = {} if reserved is None else reserved
    target_name = safe_component(rename_to, field="rename_to") if rename_to else path.name
    resolve_inside(root, category_dir)
    _make_folder(category_dir, root)
    ident = identity(path)
    is_dir = _is_folder(path)
    if dedupe:
        same_name = duplicate_in(path, category_dir, target_name)
        if same_name is None:
            pending = taken.get(category_dir / target_name)
            if pending is not None and files_identical(path, pending):
                same_name = category_dir / target_name
        if same_name is not None:
            return PlannedMove(path, same_name, "dedupe", category_dir, target_name, ident, is_dir)
    destination = unique_destination(category_dir, target_name, taken)
    taken[destination] = path
    return PlannedMove(path, destination, "move", category_dir, target_name, ident, is_dir)


def execute_move(
    plan: PlannedMove,
    *,
    root: Path,
    dedupe: bool,
    announce: Callable[[PlannedMove], None],
) -> Moved:
    """Do what ``plan`` says; when the world changed, plan again and ``announce`` it.

    A name taken since the plan, or a duplicate that is no longer one, makes a
    new plan. ``announce`` is called with it before it is carried out, so the
    caller can journal it durably first.

    Raises:
        ValueError: The destination would escape ``root``.
        OSError: The file could not be moved; it is still in place.
    """
    for attempt in range(_MAX_NAME_RACES):
        if attempt:
            plan = plan_move(
                plan.source,
                plan.folder,
                root=root,
                dedupe=dedupe,
                rename_to=plan.name,
            )
            announce(plan)
        if plan.op == "dedupe":
            if not _still_a_duplicate(plan):
                continue
            plan.source.unlink()
            return Moved(plan.destination, "dedupe", identity(plan.destination))
        try:
            move_no_clobber(plan.source, plan.destination)
        except FileExistsError:
            continue  # taken since we looked: plan again
        return Moved(plan.destination, "move", identity(plan.destination))
    raise FileExistsError(
        errno.EEXIST, "every candidate name was taken while moving", str(plan.folder)
    )


def _still_a_duplicate(plan: PlannedMove) -> bool:
    """Whether the source and the copy it was planned against still hold the same bytes.

    The bytes were compared when the move was planned, but the deletion can come
    a whole group later, and the kept copy may have been replaced meanwhile (by a
    file of the same size, or because the file planned just before it took
    another name). The source is the only copy left once it is deleted, so the
    bytes are compared again, right before. Cost: both files are read once more,
    for duplicates only.
    """
    return files_identical(plan.source, plan.destination)


def _ignore_plan(_: PlannedMove) -> None:
    return None


def move_into(
    path: Path,
    category_dir: Path,
    *,
    root: Path,
    dedupe: bool = False,
    rename_to: str | None = None,
    plan: PlannedMove | None = None,
    announce: Callable[[PlannedMove], None] = _ignore_plan,
) -> Moved:
    """Move ``path`` into ``category_dir``, never overwriting.

    ``root`` is the folder cubby manages; the destination is refused if it falls
    outside it, and nothing is moved or created in that case. ``rename_to`` sets
    the destination filename (e.g. a cleaned invoice name) and must be a single
    name, not a path; it defaults to the source's own name. With ``dedupe`` and a
    byte-identical file already present under the same name, the redundant
    ``path`` is removed instead of being kept as a `` (1)`` copy.

    ``plan`` is a :func:`plan_move` made earlier for the same arguments, carried
    out here; ``announce`` hears of any plan that replaces it (see
    :func:`execute_move`).

    Raises:
        ValueError: The destination or the new name would escape ``root``.
        OSError: The file could not be moved; it is still in place.
    """
    planned = plan or plan_move(path, category_dir, root=root, dedupe=dedupe, rename_to=rename_to)
    return execute_move(planned, root=root, dedupe=dedupe, announce=announce)
