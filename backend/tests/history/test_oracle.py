"""Timeout that committed stays indeterminate until read."""

from __future__ import annotations

from .oracle import Oracle


def test_inv08_timeout_that_committed_is_indeterminate():
    oracle = Oracle()
    op = oracle.invoke("ingest")
    # Client timed out; Postgres has the fact.
    postgres_micro = 200_000
    oracle.resolve(op, "indeterminate")
    report = oracle.report()
    assert report[0]["outcome"] == "indeterminate"
    assert report[0]["status"] == "info"
    assert oracle.shadow_micro == 0
    # Authoritative read
    oracle.resolve(op, "committed", fact_micro=postgres_micro)
    assert op.outcome == "committed"
    assert oracle.shadow_micro == 200_000
