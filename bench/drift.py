"""Drift arithmetic for the fault-injection harness.

Everything here is pure: counters in, problems out. No database, no Redis, no
network, so the checks can be tested on their own and the harness can print the
same numbers a reader can recompute by hand.

A drift is any place two records of the same money disagree:

- the ledger against the unique runs the client posted
- the settlement receipts against the ledger
- the Redis spent counter against the ledger
- a hold still open, or a reservation still waiting for an outcome
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Counters:
    """One reading of the stack, in rows and micro-USD."""

    ledger_runs: int = 0
    ledger_micro: int = 0
    receipts_runs: int = 0
    receipts_micro: int = 0
    redis_spent_micro: int = 0
    held_micro: int = 0
    open_holds: int = 0
    reserved_rows: int = 0
    ready: bool = False


@dataclass
class Checkpoint:
    label: str
    counters: Counters
    note: str = ""


def ledger_problems(counters: Counters, runs: int, micro: int) -> list[str]:
    """Money that is missing from the record, or recorded twice."""
    problems = []
    if counters.ledger_runs != runs:
        problems.append(f"ledger rows {counters.ledger_runs} != unique runs posted {runs}")
    if counters.ledger_micro != micro:
        problems.append(f"ledger {counters.ledger_micro} micro-USD != client total {micro}")
    if counters.receipts_runs != counters.ledger_runs:
        problems.append(
            f"settlement receipts {counters.receipts_runs} != ledger rows {counters.ledger_runs}"
        )
    if counters.receipts_micro != counters.ledger_micro:
        problems.append(
            f"receipts {counters.receipts_micro} micro-USD != ledger {counters.ledger_micro}"
        )
    return problems


def cache_problems(counters: Counters) -> list[str]:
    """Money the cache thinks is spent, and holds that never resolved."""
    problems = []
    if counters.redis_spent_micro != counters.ledger_micro:
        problems.append(
            f"redis spent {counters.redis_spent_micro} micro-USD != ledger {counters.ledger_micro}"
        )
    if counters.open_holds or counters.held_micro:
        problems.append(
            f"{counters.open_holds} hold(s) worth {counters.held_micro} micro-USD still open"
        )
    if counters.reserved_rows:
        problems.append(
            f"{counters.reserved_rows} reservation(s) still reserved, executing, or uncertain"
        )
    return problems


def drift(counters: Counters, runs: int, micro: int, require_ready: bool = True) -> list[str]:
    """Every disagreement at a converged checkpoint. Empty means zero drift."""
    problems = ledger_problems(counters, runs, micro) + cache_problems(counters)
    if require_ready and not counters.ready:
        problems.append("admission is not ready: holds were not rebuilt from Postgres")
    return problems


HEADER = (
    "checkpoint",
    "runs",
    "ledger",
    "receipts",
    "redis",
    "held",
    "holds",
    "reserved",
    "ready",
)


def table_rows(checkpoints: list[Checkpoint]) -> list[tuple[str, ...]]:
    """Header first, then one row per checkpoint, as strings for printing."""
    rows: list[tuple[str, ...]] = [HEADER]
    for point in checkpoints:
        c = point.counters
        rows.append(
            (
                point.label,
                str(c.ledger_runs),
                str(c.ledger_micro),
                str(c.receipts_micro),
                "down" if c.redis_spent_micro < 0 else str(c.redis_spent_micro),
                "down" if c.held_micro < 0 else str(c.held_micro),
                "down" if c.open_holds < 0 else str(c.open_holds),
                str(c.reserved_rows),
                "yes" if c.ready else "no",
            )
        )
    return rows


def format_table(checkpoints: list[Checkpoint]) -> str:
    rows = table_rows(checkpoints)
    widths = [max(len(row[index]) for row in rows) for index in range(len(HEADER))]
    lines = []
    for position, row in enumerate(rows):
        cells = [cell.ljust(widths[index]) for index, cell in enumerate(row)]
        lines.append("  ".join(cells).rstrip())
        if position == 0:
            lines.append("  ".join("-" * width for width in widths))
    return "\n".join(lines)
