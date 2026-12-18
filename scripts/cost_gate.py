#!/usr/bin/env python3
"""Fail when cost per run regresses past the measured baseline.

The workload is the deterministic plan the fault-injection harness posts: 1,000
runs, each 100 to 116 uncached input tokens, priced through the SDK's own price
book with ``allocate_case`` - the same path the API prices with. No database, no
Redis, no model calls, no network.

Baseline: 323,937 micro-USD over 1,000 runs (323.937 per run), measured on
18 December 2026 across four consecutive runs of
``scripts/fault_injection.sh`` from a clean clone (ledger 365,937 including the
14,000-token hold run, of which the plan is 323,937). The plan is deterministic
and priced in integers, so any increase is a real change to the book or to the
pricing code, not noise.

    python scripts/cost_gate.py                    # pass or fail
    python scripts/cost_gate.py --book path.json   # price against another book
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from agentcogs.kernel.attribute import allocate_case  # noqa: E402
from agentcogs.localstore import price_book  # noqa: E402

BASELINE = ROOT / "bench" / "cost-baseline.json"
RUNS = 1000
SEED = 7


def plan() -> list[tuple[str, int]]:
    """The same unique runs the fault-injection harness posts."""
    import uuid

    out = []
    for index in range(RUNS):
        run_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"agentcogs-fault:{SEED}:{index}"))
        out.append((run_id, 100 + (index % 17)))
    return out


def price(book: dict) -> int:
    total = 0
    for run_id, tokens in plan():
        case = {"calls": [{"call_id": run_id, "lanes": {"uncached_input": tokens}}], "segments": []}
        priced = allocate_case(case, book)
        total += sum(int(v) for v in priced["incurred_micro"].values())
    return total


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", default=str(BASELINE))
    parser.add_argument("--book", default=None, help="price book JSON to use instead of the packaged one")
    args = parser.parse_args()

    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
    book = json.loads(Path(args.book).read_text(encoding="utf-8")) if args.book else price_book()

    total = price(book)
    per_run = total / RUNS
    base_total = int(baseline["micro_usd"])
    base_per_run = float(baseline["micro_per_run"])
    limit = base_per_run * (1 + float(baseline.get("tolerance_pct", 0.0)) / 100)

    print(f"book            {book.get('book_id')}")
    print(f"runs            {RUNS}")
    print(f"cost total      {total} micro-USD")
    print(f"cost per run    {per_run:.3f} micro-USD   (baseline {base_per_run:.3f})")

    if per_run > limit:
        delta = per_run - base_per_run
        print(
            f"COST REGRESSION: {delta:+.3f} micro-USD per run "
            f"({delta / base_per_run * 100:+.2f}%), limit {limit:.3f}",
            file=sys.stderr,
        )
        return 1
    if per_run < base_per_run:
        print(f"cost per run is below baseline by {base_per_run - per_run:.3f}; not a regression")
    print("OK: no cost regression")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
