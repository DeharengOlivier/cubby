"""``scripts/pr_title_check.py`` enforces the conventional commit prefix on PR titles."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pr_title_check.py"
WORKFLOW = ROOT / ".github" / "workflows" / "pr-title.yml"


@pytest.fixture(scope="module")
def pt():
    spec = importlib.util.spec_from_file_location("pr_title_check", SCRIPT)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["pr_title_check"] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "title",
    [
        "feat: add a thing",
        "fix(journal): close the window",
        "docs: refresh the register",
        "refactor!: drop the old reader",
        "build(deps): bump pypdf from 6.19.0 to 7.2.0",
        "ci: pin the title check",
        "chore: release 0.5.2",
        "test: cover the crash window",
        "perf: cache the listing",
        "revert: undo the change",
    ],
)
def test_a_conventional_title_is_accepted(pt, title):
    assert pt.problem(title) is None


@pytest.mark.parametrize(
    "title",
    [
        "",
        "Write-ahead journal for file moves",
        "feat add a thing",
        "feat:no space",
        "feat: ",
        "Feat: capital",
        "feature: wrong type",
        "fix(): empty scope",
        "fix(a b): space in scope",
        "x" * 200,
    ],
)
def test_other_titles_are_refused(pt, title):
    assert pt.problem(title)


def test_a_title_with_a_newline_is_refused(pt):
    assert pt.problem("fix: one\nfix: two")


def test_the_script_reads_the_title_from_the_environment(tmp_path):
    ok = subprocess.run(
        [sys.executable, str(SCRIPT)],
        env={"PR_TITLE": "fix: a bug", "PATH": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    bad = subprocess.run(
        [sys.executable, str(SCRIPT)],
        env={"PR_TITLE": "a bug", "PATH": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    missing = subprocess.run(
        [sys.executable, str(SCRIPT)], env={"PATH": ""}, capture_output=True, text=True, check=False
    )
    assert ok.returncode == 0
    assert bad.returncode == 1
    assert "conventional" in bad.stderr
    assert missing.returncode == 2


def test_the_workflow_passes_the_title_by_environment_with_least_permissions():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert workflow["permissions"] == {"contents": "read"}
    triggers = workflow[True] if True in workflow else workflow["on"]
    assert set(triggers) == {"pull_request"}
    assert "edited" in triggers["pull_request"]["types"]
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "${{ github.event.pull_request.title }}" in text
    for step in workflow["jobs"]["title"]["steps"]:
        assert "github.event.pull_request.title" not in step.get("run", "")
        uses = step.get("uses")
        if uses:
            assert len(uses.split("@")[1]) == 40, f"{uses} is not pinned by SHA"
