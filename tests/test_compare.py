"""agentcogs compare exit codes and fixtures."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "compare"


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "agentcogs", "compare", *args],
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parents[1]),
    )


def test_compare_regression_ceiling():
    baseline = FIXTURES / "baseline.json"
    candidate = FIXTURES / "candidate.json"
    bad = _run(
        [
            "--baseline",
            str(baseline),
            "--candidate",
            str(candidate),
            "--max-cost-regression",
            "0.5",
        ]
    )
    assert bad.returncode == 1
    good = _run(
        [
            "--baseline",
            str(baseline),
            "--candidate",
            str(candidate),
            "--max-cost-regression",
            "1",
        ]
    )
    assert good.returncode == 0
    body = json.loads(good.stdout)
    assert body["ok"] is True
    assert body["baseline_cost"] == 100.0
    assert body["candidate_cost"] == 200.0
