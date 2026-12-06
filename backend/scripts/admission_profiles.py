#!/usr/bin/env python3
"""Print three admission strategy JSON profiles for the same Redis workload.

Not a route. Output belongs under docs/internal/ and is not committed.
Uses the real reserve Lua (atomic_reservation) plus two comparison strategies
that read Redis and decide without the atomic script.
"""
from __future__ import annotations

import asyncio
import json
import os
import statistics
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import redis.asyncio as redis_async

from app.services.admission import (  # noqa: E402
    keys_for,
    month_key,
    reserve,
    set_admissions_ready,
)


def _profile(name: str, decisions: list[str], latencies_ms: list[float]) -> dict:
    ordered = sorted(latencies_ms)
    p99 = ordered[int(len(ordered) * 0.99) - 1] if len(ordered) >= 100 else max(ordered or [0.0])
    return {
        "strategy": name,
        "decisions": {d: decisions.count(d) for d in sorted(set(decisions))},
        "n": len(decisions),
        "p99_ms": round(p99, 3),
        "mean_ms": round(statistics.fmean(latencies_ms), 3) if latencies_ms else 0.0,
        "pool": int(os.environ.get("DB_POOL_MAX", "20")),
    }


async def _precheck(client, ws: str, cust: str, run_id: str, estimate: int, budget: int) -> str:
    found = keys_for(ws, cust, month_key())
    spent = int(await client.get(found["spent"]) or 0)
    held = int(await client.get(found["held"]) or 0)
    if spent + held + estimate > budget:
        return "busy"
    # Non-atomic: write after the check (racy by design for the profile).
    await client.hset(found["holds"], run_id, f"{estimate}:reserved:1")
    await client.incrby(found["held"], estimate)
    return "ok"


async def _refuse_without_upper_bound(
    client, ws: str, cust: str, run_id: str, estimate: int | None, budget: int
) -> str:
    if estimate is None:
        return "busy"
    return await reserve(client, ws, cust, run_id, estimate, 30, budget)


async def _run() -> dict:
    url = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/15")
    client = redis_async.from_url(url, decode_responses=True)
    ws = str(uuid.uuid4())
    cust = str(uuid.uuid4())
    budget = 5_000_000
    n = int(os.environ.get("ADMISSION_PROFILE_N", "100"))
    estimate = 100_000
    await set_admissions_ready(client, True)

    async def measure(name: str, decide) -> dict:
        found = keys_for(ws, cust, month_key())
        await client.delete(found["spent"], found["holds"], found["exp"], found["held"])
        await client.set(found["spent"], 0)
        decisions: list[str] = []
        latencies: list[float] = []
        for i in range(n):
            run_id = f"{name}-{i}"
            started = time.perf_counter()
            decision = await decide(run_id)
            latencies.append((time.perf_counter() - started) * 1000)
            decisions.append(decision)
        return _profile(name, decisions, latencies)

    profiles = [
        await measure(
            "precheck",
            lambda run_id: _precheck(client, ws, cust, run_id, estimate, budget),
        ),
        await measure(
            "atomic_reservation",
            lambda run_id: reserve(client, ws, cust, run_id, estimate, 30, budget),
        ),
        await measure(
            "refuse_without_upper_bound",
            lambda run_id: _refuse_without_upper_bound(
                client, ws, cust, run_id, estimate if int(run_id.rsplit("-", 1)[-1]) % 7 else None, budget
            ),
        ),
    ]
    await client.aclose()
    return {"run_id": str(uuid.uuid4()), "profiles": profiles, "n": n, "budget_micro": budget}


def main() -> None:
    print(json.dumps(asyncio.run(_run()), indent=2))


if __name__ == "__main__":
    main()
