"""``scripts/ci_duration.py`` reports the wall-clock time of CI runs against a budget."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci_duration.py"


@pytest.fixture(scope="module")
def cd():
    spec = importlib.util.spec_from_file_location("ci_duration", SCRIPT)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["ci_duration"] = module
    spec.loader.exec_module(module)
    return module


def _run(seconds, conclusion="success", event="pull_request", name="CI", status="completed"):
    return {
        "name": name,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "run_started_at": "2026-12-29T10:00:00Z",
        "updated_at": f"2026-12-29T10:{seconds // 60:02d}:{seconds % 60:02d}Z",
    }


def test_nearest_rank_percentiles(cd):
    values = [float(n) for n in range(1, 101)]
    assert cd.percentile(values, 50) == 50.0
    assert cd.percentile(values, 95) == 95.0
    assert cd.percentile([7.0], 95) == 7.0


def test_only_successful_completed_pull_request_runs_of_the_workflow_count(cd):
    runs = [
        _run(100),
        _run(200),
        _run(300, conclusion="failure"),
        _run(400, conclusion="cancelled"),
        _run(500, event="push"),
        _run(600, name="PR title"),
        _run(700, status="in_progress", conclusion=""),
    ]
    report = cd.measure(runs)
    assert report.samples == (100.0, 200.0)
    assert report.p50 == 100.0
    assert report.p95 == 200.0


def test_nothing_measured_is_an_error(cd):
    with pytest.raises(cd.MeasureError):
        cd.measure([_run(10, conclusion="failure")])


def test_a_run_that_ends_before_it_starts_is_an_error(cd):
    bad = _run(10)
    bad["updated_at"] = "2026-12-29T09:59:00Z"
    with pytest.raises(cd.MeasureError):
        cd.measure([bad])


def _write(tmp_path, runs):
    path = tmp_path / "runs.json"
    path.write_text(json.dumps({"workflow_runs": runs}), encoding="utf-8")
    return path


def _script(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True, check=False
    )


def test_within_budget_exits_0_and_prints_the_figures(tmp_path):
    done = _script(_write(tmp_path, [_run(60), _run(120)]), "--budget-minutes", "10")
    assert done.returncode == 0, done.stderr
    assert "p50" in done.stdout
    assert "p95" in done.stdout


def test_over_budget_exits_1(tmp_path):
    done = _script(_write(tmp_path, [_run(60), _run(1200)]), "--budget-minutes", "10")
    assert done.returncode == 1
    assert "over budget" in done.stderr


def test_nothing_measured_exits_2(tmp_path):
    done = _script(_write(tmp_path, []))
    assert done.returncode == 2
