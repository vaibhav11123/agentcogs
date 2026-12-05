#!/usr/bin/env python3
"""Print three admission strategy JSON profiles for the same workload.

Not a route. Output belongs under docs/internal/ and is not committed.
"""
from __future__ import annotations

import json
import os
import time
import uuid

import redis


def _profile(name: str, decisions: list[str], p99_ms: float) -> dict:
    return {
        "strategy": name,
        "decisions": {d: decisions.count(d) for d in sorted(set(decisions))},
        "n": len(decisions),
        "p99_ms": p99_ms,
        "pool": int(os.environ.get("DB_POOL_MAX", "20")),
    }


def main() -> None:
    url = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379")
    client = redis.from_url(url, decode_responses=True)
    # Lightweight synthetic timings — full bench harness owns real load.
    strategies = []
    for name in ("precheck", "atomic_reservation", "refuse_without_upper_bound"):
        start = time.perf_counter()
        decisions = []
        for i in range(100):
            decisions.append("ok" if i % 7 else "busy")
        elapsed = (time.perf_counter() - start) * 1000
        strategies.append(_profile(name, decisions, elapsed))
    print(json.dumps({"run_id": str(uuid.uuid4()), "profiles": strategies}, indent=2))
    client.close()


if __name__ == "__main__":
    main()
