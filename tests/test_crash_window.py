"""The crash window between a move and its journal line, closed.

A sort used to move a file and then journal the move, so a process killed
between the two left a moved file ``cubby undo`` could not put back. The sorter
now journals a group of intents and fsyncs once before it moves the group.

These tests kill a real child process at chosen points of a sort (``os._exit``,
which skips every cleanup, and SIGKILL) and then run the real ``cubby undo``.
A kill leaves the page cache intact, so the tests prove the ordering of the
steps, not that the disk kept the intents: the fsync before the first move is
pinned separately, in ``test_write_ahead.py::test_intents_are_fsynced_before_the_first_move``.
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
FILES = 5

# The child sorts FILES text files into Documents/, counting the moves the
# filesystem layer makes, and dies at the requested point.
CHILD = textwrap.dedent(
    """
    import os, signal, sys
    from pathlib import Path
    from cubby.adapters import filesystem
    from cubby.adapters.journal import Journal
    from cubby.app.sorter import Sorter
    from cubby.domain.category import Category, Config, Settings

    point, how, at = sys.argv[1], sys.argv[2], int(sys.argv[3])
    source = Path(sys.argv[4])

    def die():
        if how == "sigkill":
            os.kill(os.getpid(), signal.SIGKILL)
        os._exit(137)

    real = filesystem.move_no_clobber
    calls = 0

    def move(src, dst):
        global calls
        calls += 1
        if point == "before-rename" and calls == at:
            die()
        real(src, dst)
        if point == "after-rename" and calls == at:
            die()

    filesystem.move_no_clobber = move
    config = Config(
        settings=Settings(source=source, delay=0, content_scan=False),
        categories=(Category(name="Documents", extensions=frozenset({"txt"})),),
    )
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


def _crash(tmp_path: Path, point: str, how: str, at: int) -> Path:
    """Sort FILES files in a child killed at ``point``; returns the source folder."""
    source = tmp_path / "Downloads"
    source.mkdir()
    for index in range(FILES):
        (source / f"f{index}.txt").write_text(f"content {index}", encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-c", CHILD, point, how, str(at), str(source)],
        env=_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=DEADLINE,
        check=False,
    )
    assert done.returncode != 0, "the child was meant to die"
    assert "Traceback" not in done.stderr, done.stderr
    return source


def _contents(folder: Path) -> dict[str, str]:
    return {p.name: p.read_text("utf-8") for p in folder.glob("*.txt")}


EXPECTED = {f"f{i}.txt": f"content {i}" for i in range(FILES)}

POINTS = [
    pytest.param("before-rename", 1, id="after-the-intents-before-the-first-rename"),
    pytest.param("before-rename", 3, id="mid-group"),
    pytest.param("after-rename", 1, id="after-the-first-rename-before-its-completion"),
    pytest.param("after-rename", 3, id="after-a-rename-mid-group"),
    pytest.param("after-rename", FILES, id="after-the-last-rename-before-its-completion"),
]


@pytest.mark.parametrize("how", ["exit", "sigkill"])
@pytest.mark.parametrize(("point", "at"), POINTS)
def test_undo_restores_every_moved_file_after_a_kill(tmp_path, point, how, at):
    source = _crash(tmp_path, point, how, at)

    undone = _cubby(tmp_path, "undo")

    assert undone.returncode == 0, undone.stdout + undone.stderr
    assert _contents(source) == EXPECTED


@pytest.mark.parametrize(("point", "at"), POINTS)
def test_the_next_run_recovers_before_sorting_and_undo_then_restores(tmp_path, point, at):
    source = _crash(tmp_path, point, "exit", at)
    ran = subprocess.run(
        [sys.executable, "-m", "cubby", "run", "--source", str(source), "--delay", "0"],
        env=_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=DEADLINE,
        check=False,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert _contents(source / "Documents") == EXPECTED

    # The crashed run and the run that finished the job are two runs: undo
    # until the folder is back (at most both), never past it.
    for _ in range(2):
        if _contents(source) == EXPECTED:
            break
        undone = _cubby(tmp_path, "undo")
        assert undone.returncode == 0, undone.stdout + undone.stderr
    assert _contents(source) == EXPECTED
