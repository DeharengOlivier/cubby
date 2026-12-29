"""Report the wall-clock time of CI runs on pull requests against a budget.

    uv run --locked python scripts/ci_duration.py                  # asks gh
    python scripts/ci_duration.py runs.json                        # a saved answer
    python scripts/ci_duration.py --days 30 --budget-minutes 10

A run's duration is the time from its start (``run_started_at``) to its last
update, which for a completed run is its end. Only completed, successful runs
of the ``CI`` workflow on ``pull_request`` events count: a failed or cancelled
run stops early and would pull the figures down. The runs list gives the latest
attempt of each run, so a rerun counts once, by its last attempt. p50 and p95
are nearest-rank. Exit 0 within the p95 budget, 1 over it, 2 when nothing could
be measured.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO = "DeharengOlivier/cubby"
WORKFLOW = "CI"
EVENT = "pull_request"
#: The p95 the register accepts (docs/READINESS.md), in minutes.
BUDGET_MINUTES = 10.0
DAYS = 90


class MeasureError(Exception):
    """Nothing trustworthy could be measured."""


@dataclass(frozen=True)
class DurationReport:
    samples: tuple[float, ...]

    @property
    def p50(self) -> float:
        return percentile(self.samples, 50)

    @property
    def p95(self) -> float:
        return percentile(self.samples, 95)


def percentile(values: Iterable[float], pct: float) -> float:
    """Nearest-rank percentile of ``values``."""
    ordered = sorted(values)
    if not ordered:
        raise MeasureError("no sample")
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def _seconds(run: Mapping[str, Any]) -> float:
    start = datetime.fromisoformat(str(run["run_started_at"]))
    end = datetime.fromisoformat(str(run["updated_at"]))
    seconds = (end - start).total_seconds()
    if seconds < 0:
        raise MeasureError(f"run {run.get('id', '?')} ends before it starts")
    return seconds


def measure(runs: Iterable[Mapping[str, Any]], workflow: str = WORKFLOW) -> DurationReport:
    """Durations in seconds of the completed, successful pull request runs of ``workflow``."""
    samples = [
        _seconds(run)
        for run in runs
        if run.get("name") == workflow
        and run.get("event") == EVENT
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
    ]
    if not samples:
        raise MeasureError(f"no successful {workflow} run on a pull request: nothing was measured")
    return DurationReport(samples=tuple(sorted(samples)))


def _gh(args: list[str]) -> str:
    try:
        return subprocess.run(
            ["gh", *args], capture_output=True, text=True, check=True, timeout=120
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise MeasureError(f"gh {args[1]} failed: {exc.stderr.strip()}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MeasureError(f"gh {args[1]} timed out after {exc.timeout} s") from exc


def runs_from_gh(repo: str, since: datetime, gh: Callable[[list[str]], str] = _gh) -> list[Any]:
    query = f"repos/{repo}/actions/runs?per_page=100&event={EVENT}&created=>={since:%Y-%m-%d}"
    total = int(gh(["api", query.replace("per_page=100", "per_page=1"), "-q", ".total_count"]))
    out = gh(["api", query, "--paginate", "-q", ".workflow_runs[]"])
    runs = [json.loads(line) for line in out.splitlines() if line.strip()]
    # With a created= filter GitHub serves at most 1000 runs and stops quietly.
    if len(runs) < total:
        raise MeasureError(f"got {len(runs)} of {total} runs: shorten --days")
    return runs


def runs_from_file(path: Path) -> list[Any]:
    data = json.loads(path.read_text("utf-8"))
    if isinstance(data, dict):
        if "workflow_runs" not in data:
            raise MeasureError(f"{path}: no workflow_runs in this object")
        data = data["workflow_runs"]
    if not isinstance(data, list):
        raise MeasureError(f"{path}: expected a list of runs or a workflow_runs object")
    return data


def main(argv: list[str] | None = None, gh: Callable[[list[str]], str] = _gh) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("runs", nargs="?", type=Path, help="runs JSON (default: ask gh)")
    parser.add_argument("--repo", default=REPO)
    parser.add_argument("--budget-minutes", type=float, default=BUDGET_MINUTES)
    parser.add_argument("--days", type=int, default=DAYS)
    args = parser.parse_args(argv)
    try:
        if args.runs:
            runs = runs_from_file(args.runs)
        else:
            runs = runs_from_gh(args.repo, datetime.now(UTC) - timedelta(days=args.days), gh)
        report = measure(runs)
    except MeasureError as exc:
        print(f"ci-duration: {exc}", file=sys.stderr)
        return 2
    print(
        f"{WORKFLOW} on pull requests: {len(report.samples)} runs, "
        f"p50 {report.p50 / 60:.1f} min, p95 {report.p95 / 60:.1f} min, "
        f"max {report.samples[-1] / 60:.1f} min (budget p95 {args.budget_minutes:g} min)"
    )
    if report.p95 > args.budget_minutes * 60:
        print("ci-duration: over budget", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
