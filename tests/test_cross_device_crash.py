"""A move across disks cut mid-copy leaves nothing half written under a real name.

On one disk a move is a link or a rename and cannot be cut in two. Across disks
the bytes are copied, and ``shutil.move`` used to copy straight to the final
name: a process killed mid-copy left a truncated file (or folder) there, with
the original still in place. The copy now goes to a temporary name in the
destination folder, is fsynced, and is renamed into place only when complete;
the source is deleted last. Recovery removes an orphan temporary whose source
still stands and finishes a move whose copy completed.

A second disk cannot be mounted in a test, so a child process is made to see
EXDEV for any link or rename of a file in the watched folder (the same fault
``test_journal_recovery`` injects), and is killed at the chosen point of the
copy. The kill is real (``os._exit`` and SIGKILL), then the real ``cubby``
command runs. The pytest process never faults anything itself.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals and fsync")

DEADLINE = 60.0
SIZE = 60_000

# Sorts one file ("f.txt" into Documents) or one folder ("invoice-archive" into Invoices)
# with every link or rename out of the watched folder failing with EXDEV, and
# dies at the requested point.
CHILD = textwrap.dedent(
    """
    import errno, os, shutil, signal, sys
    from pathlib import Path
    from cubby.adapters.journal import Journal
    from cubby.app.sorter import Sorter
    from cubby.domain.category import Category, Config, Settings

    kind, point, how, source = sys.argv[1], sys.argv[2], sys.argv[3], Path(sys.argv[4])

    def die():
        if how == "sigkill":
            os.kill(os.getpid(), signal.SIGKILL)
        os._exit(137)

    def leaves_the_source(path):
        return Path(os.fspath(path)).parent == source

    real_link, real_rename = os.link, os.rename

    def link(src, dst, *args, **kwargs):
        if leaves_the_source(src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_link(src, dst, *args, **kwargs)

    def rename(src, dst, *args, **kwargs):
        if leaves_the_source(src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_rename(src, dst, *args, **kwargs)

    os.link, os.rename = link, rename

    real_copyfile = shutil.copyfile
    copies = 0

    def copyfile(src, dst, *args, **kwargs):
        global copies
        copies += 1
        if point == "mid-copy" and copies == (1 if kind == "file" else 2):
            data = Path(src).read_bytes()
            Path(dst).write_bytes(data[: len(data) // 2])
            die()
        return real_copyfile(src, dst, *args, **kwargs)

    shutil.copyfile = copyfile

    real_unlink = os.unlink
    unlinks = 0

    def unlink(path, *args, **kwargs):
        global unlinks
        victim = Path(os.fspath(path))
        if point == "source-delete" and kind == "file" and victim == source / "f.txt":
            die()
        if point == "source-delete" and kind == "dir" and kwargs.get("dir_fd") is not None:
            unlinks += 1  # shutil.rmtree of the source: let one file go, then die
            if unlinks == 2:
                die()
        return real_unlink(path, *args, **kwargs)

    os.unlink = unlink

    if kind == "file":
        category = Category(name="Documents", extensions=frozenset({"txt"}))
    else:
        category = Category(name="Invoices", name_patterns=("invoice-archive",))
    settings = Settings(source=source, delay=0, content_scan=False)
    config = Config(settings=settings, categories=(category,))
    Sorter(config, journal=Journal()).sort_once(apply=True)
    """
)


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "CUBBY_STATE_DIR": str(tmp_path / "state"),
        "NO_COLOR": "1",
    }


def _cubby(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "cubby", *args],
        env=_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=DEADLINE,
        check=False,
    )


FILE_BYTES = ("0123456789" * (SIZE // 10)).encode()
PARTS = {"a.txt": b"a" * SIZE, "b.txt": b"b" * SIZE, "c.txt": b"c" * SIZE}


def _make(source: Path, kind: str) -> Path:
    source.mkdir()
    if kind == "file":
        item = source / "f.txt"
        item.write_bytes(FILE_BYTES)
        return item
    item = source / "invoice-archive"
    item.mkdir()
    for name, data in PARTS.items():
        (item / name).write_bytes(data)
    return item


def _crash(tmp_path: Path, kind: str, point: str, how: str) -> tuple[Path, Path]:
    source = tmp_path / "Downloads"
    item = _make(source, kind)
    done = subprocess.run(
        [sys.executable, "-c", CHILD, kind, point, how, str(source)],
        env=_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=DEADLINE,
        check=False,
    )
    assert done.returncode != 0, "the child was meant to die"
    assert "Traceback" not in done.stderr, done.stderr
    return source, item


def _tree(path: Path) -> dict[str, bytes]:
    if path.is_file():
        return {path.name: path.read_bytes()}
    return {
        p.relative_to(path).as_posix(): p.read_bytes()
        for p in sorted(path.rglob("*"))
        if p.is_file()
    }


def _final(source: Path, kind: str) -> Path:
    return (
        source
        / ("Documents" if kind == "file" else "Invoices")
        / ("f.txt" if kind == "file" else "invoice-archive")
    )


def _expected(kind: str) -> dict[str, bytes]:
    return {"f.txt": FILE_BYTES} if kind == "file" else PARTS


CASES = [
    pytest.param("file", "mid-copy", id="file-cut-mid-copy"),
    pytest.param("file", "source-delete", id="file-copied-source-not-deleted"),
    pytest.param("dir", "mid-copy", id="folder-cut-mid-copy"),
    pytest.param("dir", "source-delete", id="folder-copied-source-half-deleted"),
]


@pytest.mark.parametrize("how", ["exit", "sigkill"])
@pytest.mark.parametrize(("kind", "point"), CASES)
def test_no_truncated_copy_stands_under_the_real_name(tmp_path, kind, point, how):
    source, _ = _crash(tmp_path, kind, point, how)
    final = _final(source, kind)

    # Whatever stands at the real name is the whole thing, or nothing is there.
    assert not final.exists() or _tree(final) == _expected(kind)


@pytest.mark.parametrize("how", ["exit", "sigkill"])
@pytest.mark.parametrize(("kind", "point"), CASES)
def test_the_next_run_finishes_the_move_once_and_undo_restores_it(tmp_path, kind, point, how):
    source, item = _crash(tmp_path, kind, point, how)

    ran = _cubby(tmp_path, "run", "--source", str(source), "--delay", "0")

    assert ran.returncode == 0, ran.stdout + ran.stderr
    final = _final(source, kind)
    assert _tree(final) == _expected(kind)
    assert not item.exists()
    # One copy, no temporary and no " (1)" duplicate left in the category folder.
    assert sorted(p.name for p in final.parent.iterdir()) == [final.name]

    for _ in range(2):  # the crashed run and the run that finished it
        if item.exists():
            break
        undone = _cubby(tmp_path, "undo")
        assert undone.returncode == 0, undone.stdout + undone.stderr
    assert _tree(item) == _expected(kind)


@pytest.mark.parametrize(("kind", "point"), CASES)
def test_undo_alone_after_the_crash_leaves_the_original_whole_and_no_orphan(tmp_path, kind, point):
    source, item = _crash(tmp_path, kind, point, "exit")

    undone = _cubby(tmp_path, "undo")

    assert undone.returncode == 0, undone.stdout + undone.stderr
    assert _tree(item) == _expected(kind)
    leftovers = (
        list(_final(source, kind).parent.rglob("*")) if _final(source, kind).parent.exists() else []
    )
    assert leftovers == [], leftovers
