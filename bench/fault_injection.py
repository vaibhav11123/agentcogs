#!/usr/bin/env python3
"""Kill Redis mid-ingest, crash a budget hold mid-flight, and check for drift.

Run it through ``scripts/fault_injection.sh``: that creates a disposable
Postgres database, applies the migrations, and drops the database on exit.
Postgres must be reachable and ``redis-server`` must be on PATH. No Docker, no
model provider, no network beyond localhost.

The sequence, about thirty seconds:

1. seed a workspace with budget enforcement on and one customer
2. reserve a budget hold for one run, then SIGKILL the API
3. restart the API: the hold comes back from the ``reservations`` table
4. post unique runs from several workers; SIGKILL Redis partway through
5. keep posting while Redis is gone: Postgres commits, settlement fails
6. restart Redis empty, restart the API: holds rebuild, receipts repair spend
7. settle the crashed run and wait for the counters to agree
8. print every checkpoint and exit non-zero if anything drifted

The ledger is the record and Redis is a cache of it, so the checks compare the
ledger against the client's own total, then the receipts and the Redis counter
against the ledger. See ``bench/drift.py`` for the arithmetic.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "src"))

from bench.drift import Checkpoint, Counters, drift, format_table

API_KEY = "acg_live_faultinjection"
WORKSPACE_EMAIL = "fault@example.com"
CUSTOMER = "cust_fault"
BOOK_ID = "fixture-v1"
HOLD_TOKENS = 14_000
HOLD_ESTIMATE_MICRO = 60_000
RUNS = int(os.environ.get("FAULT_RUNS", "1000"))
WORKERS = int(os.environ.get("FAULT_WORKERS", "8"))
KILL_AFTER = int(os.environ.get("FAULT_KILL_AFTER", "300"))
RECONCILE_SECONDS = float(os.environ.get("FAULT_RECONCILE_SECONDS", "0.5"))
CONVERGE_SECONDS = float(os.environ.get("FAULT_CONVERGE_SECONDS", "30"))
RATE_PER_TOKEN_MICRO = 3  # fixture-v1 uncached input: 3 USD per million tokens


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_for(predicate, seconds: float) -> bool:
    deadline = time.perf_counter() + seconds
    while time.perf_counter() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class Stack:
    """A private Redis and API process the harness can kill on purpose."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self.redis_port = free_port()
        self.api_port = free_port()
        self.redis: subprocess.Popen | None = None
        self.redis_dir: str | None = None
        self.api: subprocess.Popen | None = None
        self._api_log = None
        log_root = os.environ.get("FAULT_LOG_DIR", "").strip()
        self.log_dir = Path(log_root) if log_root else Path(tempfile.mkdtemp(prefix="acg-fault-log-"))
        self.log_path = self.log_dir / "api.log"

    @property
    def redis_url(self) -> str:
        return f"redis://127.0.0.1:{self.redis_port}/0"

    @property
    def api_url(self) -> str:
        return f"http://127.0.0.1:{self.api_port}"

    def start_redis(self) -> None:
        if self.redis is not None and self.redis.poll() is None:
            raise RuntimeError("redis is already running; kill or stop it before starting another")
        self.redis_dir = tempfile.mkdtemp(prefix="acg-fault-redis-")
        self.redis = subprocess.Popen(
            [
                "redis-server",
                "--port",
                str(self.redis_port),
                "--bind",
                "127.0.0.1",
                "--save",
                "",
                "--appendonly",
                "no",
                "--protected-mode",
                "yes",
                "--dir",
                self.redis_dir,
                "--dbfilename",
                "dump.rdb",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        import redis

        client = redis.Redis.from_url(self.redis_url)

        def ping() -> bool:
            try:
                return bool(client.ping())
            except redis.RedisError:
                return False

        if not wait_for(ping, 10):
            raise RuntimeError("redis did not start")

    def kill_redis(self) -> int:
        """SIGKILL, not a clean shutdown: no save, no flush, no notice."""
        if self.redis is None:
            raise RuntimeError("redis is not running")
        self.redis.kill()
        self.redis.wait(timeout=5)
        code = int(self.redis.returncode)
        self.redis = None
        if self.redis_dir is not None:
            shutil.rmtree(self.redis_dir, ignore_errors=True)
            self.redis_dir = None
        return code

    def stop_redis(self) -> None:
        if self.redis is not None and self.redis.poll() is None:
            self.redis.kill()
            self.redis.wait(timeout=5)
        self.redis = None
        if self.redis_dir is not None:
            shutil.rmtree(self.redis_dir, ignore_errors=True)
            self.redis_dir = None

    def start_api(self) -> None:
        if self.api is not None and self.api.poll() is None:
            raise RuntimeError("api is already running; crash or stop it before starting another")
        env = os.environ.copy()
        env.update(
            {
                "DATABASE_URL": self.database_url,
                "REDIS_URL": self.redis_url,
                "INGEST_RATE_LIMIT": "10000000",
                "RECONCILE_INTERVAL_SECONDS": str(RECONCILE_SECONDS),
                "ENVIRONMENT": "selfhost",
                "JWT_SECRET": "fault-injection-secret",
                "DB_POOL_MAX": "10",
            }
        )
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        if self._api_log is not None and not self._api_log.closed:
            self._api_log.close()
        self._api_log = self.log_path.open("a", encoding="utf-8")
        self.api = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.api_port),
                "--log-level",
                "warning",
            ],
            cwd=str(ROOT / "backend"),
            env=env,
            stdout=self._api_log,
            stderr=subprocess.STDOUT,
        )

        def healthy() -> bool:
            if self.api.poll() is not None:
                return False
            try:
                import urllib.request

                with urllib.request.urlopen(self.api_url + "/health", timeout=0.5) as response:
                    return response.status == 200
            except Exception:
                return False

        if not wait_for(healthy, 25):
            tail = self.log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
            raise RuntimeError(f"api did not start\n{tail}")

    def crash_api(self) -> int:
        """SIGKILL: no shutdown hook, no in-flight request gets to finish."""
        if self.api is None:
            raise RuntimeError("api is not running")
        self.api.kill()
        self.api.wait(timeout=5)
        code = int(self.api.returncode)
        self.api = None
        return code

    def stop_api(self) -> None:
        if self.api is not None and self.api.poll() is None:
            self.api.terminate()
            try:
                self.api.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.api.kill()
                self.api.wait(timeout=5)
        self.api = None
        if self._api_log is not None and not self._api_log.closed:
            self._api_log.close()
            self._api_log = None

    def close(self) -> None:
        self.stop_api()
        self.stop_redis()
        if not os.environ.get("FAULT_LOG_DIR", "").strip():
            shutil.rmtree(self.log_path.parent, ignore_errors=True)


async def environment(stack: Stack) -> str:
    """Versions, so a reported number can be tied to the stack that produced it."""
    import platform

    import asyncpg
    import redis.asyncio as redis_async

    conn = await asyncpg.connect(stack.database_url)
    try:
        raw = await conn.fetchval("SHOW server_version")
    finally:
        await conn.close()
    client = redis_async.from_url(stack.redis_url, decode_responses=True)
    try:
        info = await client.info("server")
        redis_version = info.get("redis_version", "unknown")
    finally:
        await client.aclose()
    return f"python {platform.python_version()}, PostgreSQL {raw}, Redis {redis_version}"


async def seed(database_url: str) -> tuple[str, str]:
    import asyncpg

    conn = await asyncpg.connect(database_url)
    try:
        workspace_id = await conn.fetchval(
            """
            INSERT INTO workspaces (name, email, api_key, budget_enforce)
            VALUES ('Fault injection', $1, $2, TRUE)
            ON CONFLICT (email) DO UPDATE SET budget_enforce = TRUE
            RETURNING id
            """,
            WORKSPACE_EMAIL,
            API_KEY,
        )
        await conn.execute(
            """
            INSERT INTO workspace_api_keys (workspace_id, key_hash, key_last4)
            VALUES ($1, $2, $3)
            ON CONFLICT (key_hash) DO NOTHING
            """,
            workspace_id,
            hashlib.sha256(API_KEY.encode()).hexdigest(),
            API_KEY[-4:],
        )
        customer_id = await conn.fetchval(
            """
            INSERT INTO customers (workspace_id, external_id, display_name, monthly_budget_usd)
            VALUES ($1, $2, $2, 5.0)
            ON CONFLICT (workspace_id, external_id) DO UPDATE
              SET monthly_budget_usd = EXCLUDED.monthly_budget_usd
            RETURNING id
            """,
            workspace_id,
            CUSTOMER,
        )
    finally:
        await conn.close()
    return str(workspace_id), str(customer_id)


def event_for(run_id: str, tokens: int) -> dict:
    micro = tokens * RATE_PER_TOKEN_MICRO
    usd = micro / 1_000_000
    return {
        "run_id": run_id,
        "customer_id": CUSTOMER,
        "workflow_id": "fault-injection",
        "ts": int(time.time()),
        "status": "completed",
        "total_usd": usd,
        "models": {"gpt-4o-mini": {"input_tokens": tokens, "output_tokens": 0, "usd": usd}},
        "node_costs": {},
        "metadata": {},
        "error": None,
        "book_id": BOOK_ID,
        "calls": [
            {
                "call_id": "c0",
                "model": "gpt-4o-mini",
                "lanes": {
                    "uncached_input": tokens,
                    "cache_read": 0,
                    "cache_write_5m": 0,
                    "cache_write_1h": 0,
                    "cache_write_30m": 0,
                    "cache_write_12h": 0,
                    "output": 0,
                    "reasoning": 0,
                },
                "provider_input_tokens": tokens,
            }
        ],
    }


def build_plan(seed_value: int, runs: int) -> tuple[list[dict], int]:
    """Unique run ids and the client-side bill the ledger must reproduce."""
    events = []
    total = 0
    for index in range(runs):
        run_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"agentcogs-fault:{seed_value}:{index}"))
        tokens = 100 + (index % 17)
        events.append(event_for(run_id, tokens))
        total += tokens * RATE_PER_TOKEN_MICRO
    return events, total


async def measure(stack: Stack, workspace_id: str, customer_id: str) -> Counters:
    """One reading: Postgres facts and receipts, then the Redis cache."""
    import asyncpg
    import redis.asyncio as redis_async
    from app.services.admission import admissions_ready, keys_for, month_key, spent_micro, sum_holds

    conn = await asyncpg.connect(stack.database_url)
    try:
        ledger_runs, ledger_micro = await conn.fetchrow(
            "SELECT count(*), COALESCE(SUM(incurred_micro), 0) FROM ledger_facts WHERE workspace_id = $1",
            workspace_id,
        )
        receipts_runs, receipts_micro = await conn.fetchrow(
            "SELECT count(*), COALESCE(SUM(actual_micro), 0) FROM settlement_receipts WHERE workspace_id = $1",
            workspace_id,
        )
        reserved_rows = await conn.fetchval(
            """
            SELECT count(*) FROM reservations
            WHERE workspace_id = $1 AND state IN ('reserved', 'executing', 'uncertain')
            """,
            workspace_id,
        )
    finally:
        await conn.close()

    spent = -1
    held = -1
    open_holds = -1
    ready = False
    client = redis_async.from_url(stack.redis_url, decode_responses=True)
    try:
        spent = int(await spent_micro(client, workspace_id, customer_id))
        held = int(await sum_holds(client, workspace_id, customer_id))
        open_holds = len(await client.hkeys(keys_for(workspace_id, customer_id, month_key())["holds"]))
        ready = bool(await admissions_ready(client))
    except Exception:
        spent, held, open_holds, ready = -1, -1, -1, False
    finally:
        await client.aclose()

    return Counters(
        ledger_runs=int(ledger_runs),
        ledger_micro=int(ledger_micro),
        receipts_runs=int(receipts_runs),
        receipts_micro=int(receipts_micro),
        redis_spent_micro=int(spent),
        held_micro=int(held),
        open_holds=int(open_holds),
        reserved_rows=int(reserved_rows),
        ready=ready,
    )


async def record(
    stack: Stack,
    workspace_id: str,
    customer_id: str,
    checkpoints: list[Checkpoint],
    label: str,
    note: str = "",
) -> Checkpoint:
    point = Checkpoint(label=label, counters=await measure(stack, workspace_id, customer_id), note=note)
    checkpoints.append(point)
    return point


async def post(client, stack: Stack, body: dict, fence: int | None = None) -> tuple[int, dict]:
    payload = dict(body)
    if fence is not None:
        payload["fence"] = fence
    response = await client.post(
        stack.api_url + "/v1/ingest",
        json=payload,
        headers={"authorization": f"Bearer {API_KEY}"},
        timeout=30,
    )
    try:
        parsed = response.json()
    except Exception:
        parsed = {"raw": response.text[:200]}
    return response.status_code, parsed


async def admit(client, stack: Stack, run_id: str, estimate_micro: int) -> tuple[int, dict]:
    response = await client.post(
        stack.api_url + "/v1/admissions",
        json={"customer": CUSTOMER, "run_id": run_id, "estimate_micro": estimate_micro},
        headers={"authorization": f"Bearer {API_KEY}"},
        timeout=30,
    )
    try:
        parsed = response.json()
    except Exception:
        parsed = {"raw": response.text[:200]}
    return response.status_code, parsed


async def load(
    client,
    stack: Stack,
    events: list[dict],
    workspace_id: str,
    customer_id: str,
    checkpoints: list[Checkpoint],
    faults: dict,
) -> dict:
    """Post every event from WORKERS tasks and kill Redis while they run."""
    queue: asyncio.Queue = asyncio.Queue()
    for event in events:
        queue.put_nowait(event)

    state = {"accepted": 0, "in_flight": 0, "failures": [], "done": False, "pause": False}
    lock = asyncio.Lock()

    async def worker() -> None:
        while True:
            try:
                event = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            while state["pause"]:
                await asyncio.sleep(0.01)
            async with lock:
                state["in_flight"] += 1
            try:
                status, body = await post(client, stack, event)
            except Exception as exc:  # connection reset while the stack is broken
                status, body = 0, {"error": str(exc)[:200]}
            finally:
                async with lock:
                    state["in_flight"] -= 1
                queue.task_done()
            async with lock:
                if status in (200, 201, 202) and body.get("accepted"):
                    state["accepted"] += 1
                else:
                    state["failures"].append({"run_id": event["run_id"], "status": status, "body": body})

    async def watcher() -> None:
        while state["accepted"] < KILL_AFTER and not state["done"]:
            await asyncio.sleep(0.02)
        if state["done"]:
            return
        # Quiesce for one reading, so the snapshot is not a mix of two moments.
        state["pause"] = True
        settle_by = time.perf_counter() + 2
        while state["in_flight"] > 0 and time.perf_counter() < settle_by:
            await asyncio.sleep(0.005)
        await record(
            stack,
            workspace_id,
            customer_id,
            checkpoints,
            "before redis kill",
            f"{state['accepted']} accepted, writers paused for the reading",
        )
        state["pause"] = False
        # Kill while requests are in flight again.
        restart_by = time.perf_counter() + 2
        want_in_flight = max(1, WORKERS // 2)
        while state["in_flight"] < want_in_flight and time.perf_counter() < restart_by:
            await asyncio.sleep(0.002)
        faults["in_flight_at_kill"] = state["in_flight"]
        faults["accepted_at_kill"] = state["accepted"]
        faults["redis_exit"] = stack.kill_redis()
        faults["killed_at"] = time.perf_counter()

    tasks = [asyncio.create_task(worker()) for _ in range(WORKERS)]
    watcher_task = asyncio.create_task(watcher())
    await asyncio.gather(*tasks)
    state["done"] = True
    watcher_task.cancel()
    try:
        await watcher_task
    except asyncio.CancelledError:
        pass
    return state


async def converge(
    stack: Stack,
    workspace_id: str,
    customer_id: str,
    expected_runs: int,
    expected_micro: int,
    seconds: float,
) -> tuple[Counters, list[str], float]:
    started = time.perf_counter()
    counters = await measure(stack, workspace_id, customer_id)
    problems = drift(counters, expected_runs, expected_micro)
    while problems and time.perf_counter() - started < seconds:
        await asyncio.sleep(0.2)
        counters = await measure(stack, workspace_id, customer_id)
        problems = drift(counters, expected_runs, expected_micro)
    return counters, problems, time.perf_counter() - started


async def main() -> int:
    database_url = os.environ["DATABASE_URL"]
    started = time.perf_counter()
    stack = Stack(database_url)
    checkpoints: list[Checkpoint] = []
    faults: dict = {}
    verdict_problems: list[str] = []
    counters = Counters()
    recovery_started = 0.0
    exit_code = 1
    try:
        import httpx

        stack.start_redis()
        faults["environment"] = await environment(stack)
        workspace_id, customer_id = await seed(database_url)
        stack.start_api()

        events, expected_micro = build_plan(7, RUNS)
        hold_run = str(uuid.uuid5(uuid.NAMESPACE_URL, "agentcogs-fault:hold"))
        hold_micro = HOLD_TOKENS * RATE_PER_TOKEN_MICRO
        total_runs = RUNS + 1
        total_micro = expected_micro + hold_micro

        await record(stack, workspace_id, customer_id, checkpoints, "start")

        async with httpx.AsyncClient() as client:
            # 1. A hold is open when the API dies.
            status, body = await admit(client, stack, hold_run, HOLD_ESTIMATE_MICRO)
            faults["hold_admission"] = {"status": status, **body}
            if status not in (200, 201) or body.get("decision") != "ok":
                verdict_problems.append(f"hold was not reserved: {status} {body}")
            faults["api_exit"] = stack.crash_api()
            await record(
                stack,
                workspace_id,
                customer_id,
                checkpoints,
                "api killed with hold open",
                f"run {hold_run[:8]}, estimate {HOLD_ESTIMATE_MICRO} micro",
            )

            # 2. Restart: the hold has to come back from Postgres.
            stack.start_api()
            rebuilt = await record(
                stack, workspace_id, customer_id, checkpoints, "api restarted, hold rebuilt"
            )
            if rebuilt.counters.held_micro != HOLD_ESTIMATE_MICRO:
                verdict_problems.append(
                    f"hold was not rebuilt: held {rebuilt.counters.held_micro} != {HOLD_ESTIMATE_MICRO}"
                )

            # 3. Load, with Redis killed partway through.
            state = await load(client, stack, events, workspace_id, customer_id, checkpoints, faults)
            if "redis_exit" not in faults:
                verdict_problems.append(
                    "redis was never killed during the load: FAULT_KILL_AFTER was not reached"
                )
                faults["redis_exit"] = stack.kill_redis()
            await record(
                stack,
                workspace_id,
                customer_id,
                checkpoints,
                "load finished, redis dead",
                f"{state['accepted']} accepted, {len(state['failures'])} failed",
            )
            if state["accepted"] != RUNS:
                verdict_problems.append(
                    f"only {state['accepted']} of {RUNS} runs were accepted while Redis was down"
                )
            if faults.get("redis_exit", 0) != -9:
                verdict_problems.append(f"redis was not killed by signal: exit {faults.get('redis_exit')}")
            if faults.get("api_exit", 0) != -9:
                verdict_problems.append(f"api was not killed by signal: exit {faults.get('api_exit')}")
            if faults.get("in_flight_at_kill", 0) < 1:
                verdict_problems.append("redis was killed with no ingest in flight")

            # 4. Redis comes back empty.
            stack.start_redis()
            recovery_started = time.perf_counter()
            await record(stack, workspace_id, customer_id, checkpoints, "redis restarted empty")

            # 5. Until holds rebuild, admission must refuse rather than guess.
            status, body = await admit(client, stack, str(uuid.uuid4()), HOLD_ESTIMATE_MICRO)
            faults["refused_during_rebuild"] = {"status": status, "detail": body.get("detail")}
            if status != 503 or body.get("detail") != "ADMISSION_REBUILDING":
                verdict_problems.append(
                    f"admission did not refuse during rebuild: {status} {body.get('detail')}"
                )

            # 6. The running process cannot rebuild by itself: restart it.
            faults["api_exit_2"] = stack.crash_api()
            stack.start_api()
            rebuilt_again = await record(
                stack, workspace_id, customer_id, checkpoints, "api restarted, holds rebuilt"
            )
            if rebuilt_again.counters.held_micro != HOLD_ESTIMATE_MICRO:
                verdict_problems.append(
                    "hold did not survive the Redis loss: held "
                    f"{rebuilt_again.counters.held_micro} != {HOLD_ESTIMATE_MICRO}"
                )
            if not rebuilt_again.counters.ready:
                verdict_problems.append("admission did not become ready after the rebuild")

            # 7. The crashed run finally settles, with the fence from its admission.
            fence = int(faults["hold_admission"].get("fence") or 1)
            status, body = await post(client, stack, event_for(hold_run, HOLD_TOKENS), fence=fence)
            faults["hold_settle"] = {"status": status, **body}
            if status not in (200, 201, 202) or not body.get("accepted"):
                verdict_problems.append(f"crashed run did not settle: {status} {body}")

            counters, problems, _waited = await converge(
                stack, workspace_id, customer_id, total_runs, total_micro, CONVERGE_SECONDS
            )
            checkpoints.append(Checkpoint(label="converged", counters=counters))
            verdict_problems.extend(problems)
            faults["converge_seconds"] = round(time.perf_counter() - recovery_started, 2)
            faults["elapsed_seconds"] = round(time.perf_counter() - started, 2)
            faults["total_runs"] = total_runs
            faults["total_micro"] = total_micro
            faults["drift_micro"] = counters.ledger_micro - total_micro
    except Exception as exc:  # a broken stack must still print what it saw
        import traceback

        traceback.print_exc()
        verdict_problems.append(f"harness error: {type(exc).__name__}: {exc}")
        faults["elapsed_seconds"] = round(time.perf_counter() - started, 2)
        if stack.log_path.exists():
            tail = stack.log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-8:]
            if tail:
                print("api log tail:")
                for line in tail:
                    print(f"  {line}")
    finally:
        stack.close()

    print()
    print(format_table(checkpoints))
    print("money columns are micro-USD; down means Redis was not reachable")
    print()
    print(
        f"runs: {faults.get('total_runs')} unique, client total {faults.get('total_micro')} micro-USD "
        f"(${faults.get('total_micro', 0) / 1_000_000:.6f})"
    )
    print(
        "faults: "
        f"api killed with a hold open (exit {faults.get('api_exit')}), "
        f"redis killed with {faults.get('in_flight_at_kill')} ingest in flight (exit {faults.get('redis_exit')}), "
        f"admission refused while rebuilding ({faults.get('refused_during_rebuild', {}).get('status')}), "
        f"hold settled after both (fence {faults.get('hold_admission', {}).get('fence')})"
    )
    print(
        f"drift: {faults.get('drift_micro')} micro-USD "
        f"(ledger {counters.ledger_micro} vs client {faults.get('total_micro')}), "
        f"redis spent {counters.redis_spent_micro}, receipts {counters.receipts_micro}, "
        f"open holds {counters.open_holds}"
    )
    print(f"environment: {faults.get('environment', 'unknown')}")
    print(
        f"recovery: {faults.get('converge_seconds')} s from the Redis restart to zero drift, "
        f"{faults.get('elapsed_seconds')} s total"
    )
    if verdict_problems:
        print()
        print("FAILED")
        for problem in verdict_problems:
            print(f"  - {problem}")
    else:
        print()
        print(f"ZERO DRIFT: ledger = receipts = redis spent = {faults.get('total_micro')} micro-USD, "
              f"{faults.get('total_runs')} runs, 0 holds open")
        exit_code = 0
    return exit_code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
