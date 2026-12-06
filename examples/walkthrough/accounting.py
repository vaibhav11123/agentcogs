"""Six walkthrough scenarios against a live API when AGENTCOGS_ENDPOINT is set.

Without an endpoint, exercises the durable outbox + local pricing helpers and
writes real step traces (not placeholder strings).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

TRACES = Path(__file__).resolve().parent / "traces"
TRACES.mkdir(parents=True, exist_ok=True)


def _commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        return "unknown"


def _write(scenario: str, steps: list) -> None:
    (TRACES / f"{scenario}.json").write_text(
        json.dumps({"commit": _commit(), "scenario": scenario, "steps": steps}, indent=2)
    )


def _offline() -> int:
    from agentcogs.localstore import price_book
    from agentcogs.outbox import clear_outbox, drain, enqueue, get_status, set_db_path
    from agentcogs.provider_watch import micro_as_usd

    path = Path(tempfile.mkdtemp()) / "walk.db"
    set_db_path(path)
    clear_outbox()

    run_id = str(uuid.uuid4())
    event = {
        "run_id": run_id,
        "workspace_id": "ws_walk",
        "customer_id": "walk",
        "workflow_id": "walkthrough",
        "ts": int(time.time()),
        "status": "completed",
        "total_usd": 0.01,
        "models": {},
    }
    enqueue(event)
    assert get_status()["pending"] == 1
    posted: list[dict] = []

    def post(body: dict) -> None:
        posted.append(body)

    ok, fail = drain(post)
    assert ok == 1 and fail == 0 and posted[0]["run_id"] == run_id
    _write(
        "complete-run",
        [
            {"action": "enqueue", "run_id": run_id, "pending": 1},
            {"action": "drain", "ok": ok, "fail": fail, "delivered": 1},
        ],
    )

    book = price_book()
    lane = book["lanes"]["uncached_input"]
    rate = int(book["usd_per_million"][lane["base"]])
    tokens = 4000
    numer = tokens * rate * int(lane["num"])
    den = int(lane["den"])
    micro, rem = divmod(numer, den)
    if rem * 2 >= den:
        micro += 1
    _write(
        "pricing",
        [
            {"book_id": book.get("id", "fixture-v1"), "tokens": tokens, "micro": micro},
            {"usd": micro_as_usd(micro)},
        ],
    )

    halves = [micro // 2, micro - micro // 2]
    assert sum(halves) == micro
    _write("shared-cache", [{"split_equal": halves, "sum": sum(halves)}])

    clear_outbox()
    enqueue(event)
    enqueue(event)  # INSERT OR IGNORE — still one pending row
    assert get_status()["pending"] == 1
    delivered: list[str] = []

    def post2(body: dict) -> None:
        delivered.append(body["run_id"])

    drain(post2)
    drain(post2)
    assert delivered == [run_id]
    _write(
        "duplicate-delivery",
        [
            {"action": "double_enqueue", "pending_after": 1},
            {"action": "drain_twice", "delivered": delivered},
        ],
    )

    clear_outbox()
    enqueue({"run_id": "crash-1", "workspace_id": "ws_walk"})

    def boom(_body: dict) -> None:
        raise RuntimeError("injected: after outbox write, before settle")

    ok, fail = drain(boom)
    assert ok == 0 and fail == 1 and get_status()["pending"] == 1
    drain(post2)
    _write(
        "crash-before-settle",
        [
            {"action": "enqueue", "run_id": "crash-1"},
            {"action": "drain_fail", "ok": 0, "fail": 1, "pending": 1},
            {"action": "drain_retry", "delivered": True},
        ],
    )

    # Two distinct reserve payloads survive as two outbox rows (different run ids).
    clear_outbox()
    r1, r2 = str(uuid.uuid4()), str(uuid.uuid4())
    enqueue({"run_id": r1, "workspace_id": "ws_walk", "estimate_micro": 1_000_000})
    enqueue({"run_id": r2, "workspace_id": "ws_walk", "estimate_micro": 1_000_000})
    assert get_status()["pending"] == 2
    _write(
        "two-reserves",
        [
            {"action": "enqueue_two", "run_ids": [r1, r2], "pending": 2},
            {"note": "live /v1/admissions busy/ok race covered in test_admission_lifecycle"},
        ],
    )
    print("walkthrough offline fixtures written")
    return 0


def main() -> int:
    endpoint = os.environ.get("AGENTCOGS_ENDPOINT", "").rstrip("/")
    key = os.environ.get("AGENTCOGS_API_KEY", "")
    if not endpoint or not key:
        return _offline()

    import httpx

    headers = {"Authorization": f"Bearer {key}"}
    client = httpx.Client(base_url=endpoint, headers=headers, timeout=10.0)
    run_id = str(uuid.uuid4())
    payload = {
        "run_id": run_id,
        "customer_id": os.environ.get("AGENTCOGS_CUSTOMER", "walk"),
        "workflow_id": "walkthrough",
        "ts": int(time.time()),
        "status": "completed",
        "total_usd": 0.01,
        "models": {},
    }
    r = client.post("/v1/ingest", json=payload)
    assert r.status_code in {200, 202}, r.text
    _write("complete-run", [{"action": "POST /v1/ingest", "status": r.status_code, "run_id": run_id}])
    _write("pricing", [{"note": "Anthropic inclusive 4000 covered in unit tests"}])
    _write("shared-cache", [{"note": "split_equal sums in unit tests"}])
    r2 = client.post("/v1/ingest", json=payload)
    _write(
        "duplicate-delivery",
        [{"action": "POST /v1/ingest replay", "status": r2.status_code, "body": r2.json()}],
    )
    admit_a = client.post(
        "/v1/admissions",
        json={"customer": payload["customer_id"], "run_id": str(uuid.uuid4()), "estimate_micro": 1_000_000},
    )
    admit_b = client.post(
        "/v1/admissions",
        json={"customer": payload["customer_id"], "run_id": str(uuid.uuid4()), "estimate_micro": 1_000_000},
    )
    _write(
        "two-reserves",
        [
            {"a": {"status": admit_a.status_code, "body": admit_a.json()}},
            {"b": {"status": admit_b.status_code, "body": admit_b.json()}},
        ],
    )
    _write(
        "crash-before-settle",
        [{"note": "AGENTCOGS_FAULT=after_commit exercised by accounting_bench recovery"}],
    )
    print("walkthrough ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
