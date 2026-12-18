#!/usr/bin/env python3
"""SIGKILL Postgres mid-ingest, restart it, and check the ledger.

The database is created and destroyed by this script: initdb into a temp
directory, its own port and socket directory, migrations applied here. Nothing
attaches to a server it cannot restart, which is what made the earlier attempt
unmeasurable - a SIGKILLed postmaster leaves its backends holding the socket and
pg_ctl refuses to start against the pid still named in postmaster.pid.

    python3 bench/pg_kill.py            # needs initdb, pg_ctl and psql on PATH

Reports: accepted runs, ledger vs client total, receipts vs ledger, open holds,
reserved rows, and how long recovery took.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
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

import bench.fault_injection as fi  # noqa: E402
from bench.fault_injection import (  # noqa: E402
    HOLD_ESTIMATE_MICRO,
    HOLD_TOKENS,
    RATE_PER_TOKEN_MICRO,
    RUNS,
    WORKERS,
    Stack,
    admit,
    build_plan,
    converge,
    event_for,
    post,
    seed,
)

PGBIN = os.environ.get("PGBIN", "")
KILL_AT = int(os.environ.get("PG_KILL_AT", "300"))
DOWN_SECONDS = float(os.environ.get("PG_DOWN_SECONDS", "5"))
ATTEMPTS = int(os.environ.get("PG_ATTEMPTS", "8"))


def tool(name: str) -> str:
    return os.path.join(PGBIN, name) if PGBIN else name


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class Cluster:
    """A Postgres this script starts, kills and restarts itself."""

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="pgkill-"))
        self.data = self.root / "data"
        self.sock = self.root / "sock"
        self.sock.mkdir()
        self.log = self.root / "server.log"
        self.port = free_port()
        self.db = "pgkill"

    @property
    def admin_url(self) -> str:
        return f"postgresql://postgres:postgres@127.0.0.1:{self.port}/postgres"

    @property
    def url(self) -> str:
        return f"postgresql://postgres:postgres@127.0.0.1:{self.port}/{self.db}"

    def init(self) -> None:
        subprocess.run(
            [tool("initdb"), "-D", str(self.data), "-U", "postgres", "--auth=trust"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )

    def start(self) -> None:
        subprocess.run(
            [
                tool("pg_ctl"), "-D", str(self.data), "-l", str(self.log),
                "-o", f"-p {self.port} -c listen_addresses=127.0.0.1 -c unix_socket_directories={self.sock}",
                "start",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        deadline = time.perf_counter() + 30
        while time.perf_counter() < deadline:
            if subprocess.run([tool("psql"), self.admin_url, "-c", "select 1"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                return
            time.sleep(0.1)
        raise RuntimeError("cluster did not become ready")

    def migrate(self) -> None:
        subprocess.run([tool("psql"), self.admin_url, "-c", f"CREATE DATABASE {self.db}"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        for migration in sorted((ROOT / "backend" / "migrations" / "versions").glob("*.sql")):
            subprocess.run([tool("psql"), self.url, "-v", "ON_ERROR_STOP=1", "-f", str(migration)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)

    def kill(self) -> int:
        pid = int((self.data / "postmaster.pid").read_text().split()[0])
        os.kill(pid, signal.SIGKILL)
        return pid

    def wait_gone(self, pid: int, seconds: float = 20.0) -> None:
        """Wait until the pid is really gone: a zombie still answers kill -0."""
        deadline = time.perf_counter() + seconds
        stat = Path(f"/proc/{pid}/stat")
        while time.perf_counter() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return
            try:
                if stat.read_text().split()[2] == "Z":
                    return
            except OSError:
                return
            time.sleep(0.05)

    def clear_locks(self) -> None:
        for path in (self.data / "postmaster.pid", self.sock / f".s.PGSQL.{self.port}",
                     self.sock / f".s.PGSQL.{self.port}.lock"):
            try:
                path.unlink()
            except OSError:
                pass

    def stop(self) -> None:
        subprocess.run([tool("pg_ctl"), "-D", str(self.data), "-m", "immediate", "stop"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        shutil.rmtree(self.root, ignore_errors=True)


async def main() -> int:
    cluster = Cluster()
    summary: dict = {"scenario": "postgres-kill", "kill_at": KILL_AT, "down_seconds": DOWN_SECONDS}
    stack = Stack(cluster.url)
    try:
        cluster.init()
        cluster.start()
        cluster.migrate()
        summary["environment"] = {"postgres": subprocess.run(
            [tool("psql"), cluster.url, "-tAc", "select version()"],
            capture_output=True, text=True).stdout.strip()[:60], "port": cluster.port}

        stack.start_redis()
        workspace_id, customer_id = await seed(cluster.url)
        stack.start_api()

        events, expected_micro = build_plan(7, RUNS)
        hold_run = str(uuid.uuid5(uuid.NAMESPACE_URL, "agentcogs-pgkill:hold"))
        hold_micro = HOLD_TOKENS * RATE_PER_TOKEN_MICRO

        import httpx

        async with httpx.AsyncClient() as client:
            status, body = await admit(client, stack, hold_run, HOLD_ESTIMATE_MICRO)
            summary["hold_admission"] = {"status": status, "decision": body.get("decision")}
            fence = int(body.get("fence") or 1)

            queue: asyncio.Queue = asyncio.Queue()
            for event in events:
                queue.put_nowait(event)
            state = {"accepted": 0, "in_flight": 0, "failed": 0, "retried": 0, "dead": False}
            lock = asyncio.Lock()

            async def worker() -> None:
                while True:
                    try:
                        event = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    async with lock:
                        state["in_flight"] += 1
                    ok = False
                    for attempt in range(ATTEMPTS):
                        try:
                            status, body = await post(client, stack, event)
                        except Exception:
                            status, body = 0, {}
                        if status in (200, 201, 202) and body.get("accepted"):
                            ok = True
                            break
                        if state["dead"]:
                            state["retried"] += 1
                        await asyncio.sleep(min(0.05 * (attempt + 1), 1.0))
                    async with lock:
                        state["in_flight"] -= 1
                        state["accepted" if ok else "failed"] += 1
                    queue.task_done()

            async def killer() -> None:
                while state["accepted"] < KILL_AT:
                    await asyncio.sleep(0.02)
                state["dead"] = True
                summary["accepted_at_kill"] = state["accepted"]
                summary["in_flight_at_kill"] = state["in_flight"]
                pid = cluster.kill()
                killed = time.perf_counter()
                summary["postmaster_pid"] = pid
                cluster.wait_gone(pid)
                summary["postmaster_gone_seconds"] = round(time.perf_counter() - killed, 2)
                await asyncio.sleep(DOWN_SECONDS)  # a real outage, not a blip
                cluster.clear_locks()
                cluster.start()
                summary["postgres_back_seconds"] = round(time.perf_counter() - killed, 2)
                state["dead"] = False

            load_started = time.perf_counter()
            await asyncio.gather(killer(), *[worker() for _ in range(WORKERS)])
            summary["load_seconds"] = round(time.perf_counter() - load_started, 2)
            summary["accepted"] = state["accepted"]
            summary["failed_after_retries"] = state["failed"]
            summary["retries_while_dead"] = state["retried"]

            status, body = await post(client, stack, event_for(hold_run, HOLD_TOKENS), fence=fence)
            summary["hold_settle"] = {"status": status, "accepted": body.get("accepted")}
            status2, body2 = await post(client, stack, event_for(hold_run, HOLD_TOKENS), fence=fence)
            summary["hold_settle_again"] = {"status": status2, "accepted": body2.get("accepted")}

            total_runs = RUNS + 1
            total_micro = expected_micro + hold_micro
            counters, problems, waited = await converge(
                stack, workspace_id, customer_id, total_runs, total_micro, 30
            )
            summary["converge_seconds"] = round(waited, 2)
            summary["counters"] = counters.__dict__
            summary["expected"] = {"runs": total_runs, "micro": total_micro}
            summary["drift_micro"] = counters.ledger_micro - total_micro
            summary["receipts_minus_ledger"] = counters.receipts_micro - counters.ledger_micro
            summary["problems"] = problems
    finally:
        stack.stop_redis()
        if stack.api is not None and stack.api.poll() is None:
            stack.api.kill()
        cluster.stop()

    print(json.dumps(summary, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
