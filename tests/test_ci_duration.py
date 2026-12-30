"""``scripts/ci_duration.py`` reports the wall-clock time of CI runs against a budget."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime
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


def test_malformed_json_exits_2_with_context(tmp_path):
    path = tmp_path / "runs.json"
    path.write_text("{not json", encoding="utf-8")
    done = _script(path)
    assert done.returncode == 2
    assert "Traceback" not in done.stderr
    assert "runs.json" in done.stderr


def test_missing_runs_file_exits_2(tmp_path):
    done = _script(tmp_path / "absent.json")
    assert done.returncode == 2
    assert "Traceback" not in done.stderr


def test_run_without_start_time_exits_2(tmp_path):
    run = _run(60)
    del run["run_started_at"]
    done = _script(_write(tmp_path, [run]))
    assert done.returncode == 2
    assert "Traceback" not in done.stderr
    assert "run_started_at" in done.stderr


def test_unparseable_timestamp_exits_2(tmp_path):
    run = _run(60)
    run["updated_at"] = "yesterday"
    done = _script(_write(tmp_path, [run]))
    assert done.returncode == 2
    assert "Traceback" not in done.stderr
    assert "yesterday" in done.stderr


def test_non_object_run_is_an_error_not_a_crash(cd):
    with pytest.raises(cd.MeasureError):
        cd.measure(["nope"])


def test_missing_gh_binary_exits_2(tmp_path):
    env = {"PATH": str(tmp_path), "HOME": str(tmp_path)}
    done = subprocess.run(
        [sys.executable, str(SCRIPT)], capture_output=True, text=True, check=False, env=env
    )
    assert done.returncode == 2
    assert "Traceback" not in done.stderr
    assert "gh" in done.stderr


SINCE = datetime(2026, 10, 1, tzinfo=UTC)


def _fake_gh(total, runs):
    calls = []

    def gh(args):
        calls.append(args)
        if "-q" in args and args[args.index("-q") + 1] == ".total_count":
            return f"{total}\n"
        return "".join(json.dumps(run) + "\n" for run in runs)

    gh.calls = calls
    return gh


def test_gh_path_returns_the_runs_and_builds_an_encoded_query(cd):
    gh = _fake_gh(2, [_run(60), _run(120)])
    runs = cd.runs_from_gh("o/r", SINCE, gh)
    assert len(runs) == 2
    count_query, list_query = gh.calls[0][1], gh.calls[1][1]
    assert "per_page=1&" in count_query
    assert "per_page=100" in list_query
    assert "created=%3E%3D2026-10-01" in list_query


def test_gh_truncation_is_an_error(cd):
    with pytest.raises(cd.MeasureError, match="1 of 5 runs"):
        cd.runs_from_gh("o/r", SINCE, _fake_gh(5, [_run(60)]))


def test_gh_non_numeric_total_is_an_error(cd):
    with pytest.raises(cd.MeasureError, match="total_count"):
        cd.runs_from_gh("o/r", SINCE, _fake_gh("many", []))


def test_gh_bad_json_line_is_an_error(cd):
    def gh(args):
        return "1\n" if ".total_count" in args else "{broken\n"

    with pytest.raises(cd.MeasureError, match="gh"):
        cd.runs_from_gh("o/r", SINCE, gh)


def test_gh_failure_and_timeout_become_measure_errors(cd, monkeypatch):
    def failing(*_a, **_k):
        raise subprocess.CalledProcessError(1, ["gh"], stderr="auth required\n")

    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired(["gh"], 120)

    monkeypatch.setattr(cd.subprocess, "run", failing)
    with pytest.raises(cd.MeasureError, match="auth required"):
        cd._gh(["api", "x"])
    monkeypatch.setattr(cd.subprocess, "run", slow)
    with pytest.raises(cd.MeasureError, match="timed out"):
        cd._gh(["api", "x"])


def test_main_with_failing_fake_gh_exits_2(cd):
    def gh(args):
        raise cd.MeasureError("gh api failed: boom")

    assert cd.main([], gh=gh) == 2
