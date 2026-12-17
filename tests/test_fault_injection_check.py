"""The fault-injection drift checker has to fail when it should.

The harness prints a checkpoint table and exits 0 only when every number agrees.
These tests feed the checker counters that disagree in one way at a time, so a
check that silently stops checking fails here first.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

BENCH = Path(__file__).resolve().parents[1] / "bench" / "drift.py"
_spec = importlib.util.spec_from_file_location("bench_drift", BENCH)
drift = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["bench_drift"] = drift
_spec.loader.exec_module(drift)

Counters = drift.Counters
Checkpoint = drift.Checkpoint


def converged(**overrides) -> Counters:
    base = {
        "ledger_runs": 100,
        "ledger_micro": 30_000,
        "receipts_runs": 100,
        "receipts_micro": 30_000,
        "redis_spent_micro": 30_000,
        "held_micro": 0,
        "open_holds": 0,
        "reserved_rows": 0,
        "ready": True,
    }
    base.update(overrides)
    return Counters(**base)


def test_agreement_is_zero_drift():
    assert drift.drift(converged(), 100, 30_000) == []


def test_a_lost_run_is_drift():
    problems = drift.drift(converged(ledger_runs=99, ledger_micro=29_700), 100, 30_000)
    assert any("ledger rows 99" in problem for problem in problems)
    assert any("ledger 29700" in problem for problem in problems)


def test_a_run_charged_twice_is_drift():
    problems = drift.drift(converged(ledger_runs=101, ledger_micro=30_300), 100, 30_000)
    assert any("ledger rows 101" in problem for problem in problems)


def test_missing_receipts_are_drift():
    problems = drift.drift(converged(receipts_runs=98, receipts_micro=29_400), 100, 30_000)
    assert any("receipts 98" in problem for problem in problems)
    assert any("receipts 29400" in problem for problem in problems)


def test_a_redis_counter_ahead_of_the_ledger_is_drift():
    problems = drift.drift(converged(redis_spent_micro=30_100), 100, 30_000)
    assert problems == ["redis spent 30100 micro-USD != ledger 30000"]


def test_a_redis_counter_behind_the_ledger_is_drift():
    problems = drift.drift(converged(redis_spent_micro=0), 100, 30_000)
    assert problems == ["redis spent 0 micro-USD != ledger 30000"]


def test_an_open_hold_is_drift():
    problems = drift.drift(converged(held_micro=60_000, open_holds=1), 100, 30_000)
    assert any("1 hold(s) worth 60000" in problem for problem in problems)


def test_a_reservation_without_an_outcome_is_drift():
    problems = drift.drift(converged(reserved_rows=1), 100, 30_000)
    assert any("1 reservation(s) still reserved" in problem for problem in problems)


def test_an_unrebuilt_cache_is_drift():
    problems = drift.drift(converged(ready=False), 100, 30_000)
    assert problems == ["admission is not ready: holds were not rebuilt from Postgres"]
    assert drift.drift(converged(ready=False), 100, 30_000, require_ready=False) == []


def test_an_unreadable_redis_is_reported_as_down():
    table = drift.table_rows(
        [
            Checkpoint(label="start", counters=converged()),
            Checkpoint(label="redis dead", counters=converged(redis_spent_micro=-1, held_micro=-1, open_holds=-1)),
        ]
    )
    assert table[0][0] == "checkpoint"
    assert table[2][4:7] == ("down", "down", "down")
    assert table[1][4] == "30000"


def test_the_table_has_one_row_per_checkpoint_and_aligned_columns():
    checkpoints = [
        Checkpoint(label="start", counters=converged(ledger_runs=0, ledger_micro=0, receipts_runs=0, receipts_micro=0, redis_spent_micro=0, ready=False)),
        Checkpoint(label="converged", counters=converged()),
    ]
    rendered = drift.format_table(checkpoints)
    lines = rendered.splitlines()
    assert len(lines) == 4  # header, rule, two rows
    assert lines[2].startswith("start")
    assert lines[3].startswith("converged")
    assert len({len(line.rstrip()) > 0 for line in lines}) == 1
