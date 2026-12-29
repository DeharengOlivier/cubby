"""``scripts/readiness_check.py`` holds the register to what it cites."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "readiness_check.py"

LOG = (
    "## 5. Release log\n\n| Date | Release tag | Gate status | Open blockers |\n|---|---|---|---|\n"
)


@pytest.fixture(scope="module")
def rc():
    spec = importlib.util.spec_from_file_location("readiness_check", SCRIPT)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["readiness_check"] = module
    spec.loader.exec_module(module)
    return module


def _project(tmp_path, register, version="1.2.3", files=()):
    (tmp_path / "docs").mkdir(exist_ok=True)
    (tmp_path / "docs" / "READINESS.md").write_text(register, encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nversion = "{version}"\n', encoding="utf-8"
    )
    for name in files:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")
    return tmp_path


def _row(tag="v1.2.3"):
    return LOG + f"| 2026-12-29 | {tag} | PASS | none |\n"


def test_a_complete_register_has_no_problem(rc, tmp_path):
    register = "Evidence: `docs/audits/a.md`, `tests/test_x.py`.\n\n" + _row()
    root = _project(tmp_path, register, files=["docs/audits/a.md", "tests/test_x.py"])
    assert rc.check(root) == []


def test_a_cited_file_that_does_not_exist_is_a_problem(rc, tmp_path):
    root = _project(tmp_path, "See `docs/audits/missing.md`.\n\n" + _row())
    problems = rc.check(root)
    assert len(problems) == 1
    assert "docs/audits/missing.md" in problems[0]


@pytest.mark.parametrize("cited", ["docs/audits/*.md", "docs/<name>.md", "tests/test_x.py::test_y"])
def test_globs_placeholders_and_test_ids_are_resolved_or_skipped(rc, tmp_path, cited):
    root = _project(tmp_path, f"See `{cited}`.\n\n" + _row(), files=["tests/test_x.py"])
    assert rc.check(root) == []


def test_a_release_log_without_the_current_version_is_a_problem(rc, tmp_path):
    root = _project(tmp_path, _row("v1.2.2"), version="1.2.3")
    problems = rc.check(root)
    assert len(problems) == 1
    assert "v1.2.3" in problems[0]


def test_the_tag_must_be_in_a_row_of_the_release_log_not_elsewhere(rc, tmp_path):
    root = _project(tmp_path, "Prose about v1.2.3.\n\n" + _row("v1.2.2"))
    assert any("v1.2.3" in p for p in rc.check(root))


def test_a_version_that_is_a_prefix_of_another_tag_does_not_match(rc, tmp_path):
    root = _project(tmp_path, _row("v1.2.30"), version="1.2.3")
    assert any("v1.2.3" in p for p in rc.check(root))


def test_a_register_without_a_release_log_is_a_problem(rc, tmp_path):
    root = _project(tmp_path, "No log here.\n")
    assert any("release log" in p for p in rc.check(root))


def test_a_mutation_round_cited_but_absent_from_its_document_is_a_problem(rc, tmp_path):
    register = (
        "| Mutation | PASS | `docs/audits/mutation.md`: mutation score (round 14) |\n\n" + _row()
    )
    root = _project(tmp_path, register, files=["docs/audits/mutation.md"])
    (root / "docs" / "audits" / "mutation.md").write_text("## Round 13 (x)\n", encoding="utf-8")
    problems = rc.check(root)
    assert len(problems) == 1
    assert "round 14" in problems[0].lower()


def test_a_mutation_round_present_as_heading_or_table_row_passes(rc, tmp_path):
    register = "Mutation `docs/audits/mutation.md`: round 13 and round 12.\n\n" + _row()
    root = _project(tmp_path, register, files=["docs/audits/mutation.md"])
    (root / "docs" / "audits" / "mutation.md").write_text(
        "| 12: after a test | 1 |\n\n## Round 13 (x)\n", encoding="utf-8"
    )
    assert rc.check(root) == []


def _with_header(register, header):
    return header + "\n\n" + register


def test_a_header_citing_a_release_older_than_the_latest_log_row_is_a_problem(rc, tmp_path):
    register = _with_header(_row("v1.2.3"), "Last reviewed: 2026-12-01, at release 1.2.2.")
    problems = rc.check(_project(tmp_path, register))
    assert len(problems) == 1
    assert "1.2.2" in problems[0]
    assert "1.2.3" in problems[0]


def test_a_header_citing_the_latest_release_passes(rc, tmp_path):
    register = _with_header(_row("v1.2.3"), "Last reviewed: 2026-12-29, at release 1.2.3.")
    assert rc.check(_project(tmp_path, register)) == []


def test_the_latest_row_is_found_by_version_not_by_position(rc, tmp_path):
    log = _row("v1.2.3") + "| 2026-09-01 | v1.10.0 | PASS | none |\n"
    register = _with_header(log, "Last reviewed: 2026-12-29, at release 1.2.3.")
    problems = rc.check(_project(tmp_path, register, version="1.10.0"))
    assert len(problems) == 1
    assert "1.10.0" in problems[0]


def test_a_register_without_a_release_in_its_header_is_a_problem(rc, tmp_path):
    register = _with_header(_row(), "Last reviewed: 2026-12-29.")
    problems = rc.check(_project(tmp_path, register))
    assert len(problems) == 1
    assert "header" in problems[0]


def test_the_script_exits_1_and_names_the_problem(tmp_path):
    root = _project(tmp_path, "See `docs/nope.md`.\n\n" + _row("v0.0.1"))
    done = subprocess.run(
        [sys.executable, str(SCRIPT), str(root)], capture_output=True, text=True, check=False
    )
    assert done.returncode == 1
    assert "docs/nope.md" in done.stderr


def test_the_script_exits_0_when_the_register_holds(tmp_path):
    root = _project(tmp_path, _row())
    done = subprocess.run(
        [sys.executable, str(SCRIPT), str(root)], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


def test_the_real_register_passes(rc):
    assert rc.check(ROOT) == []
