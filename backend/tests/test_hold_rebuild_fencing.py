"""Deterministically reject a stale hold snapshot using the real Postgres and Redis services."""
from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
if not DATABASE_URL or not REDIS_URL:
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail("DATABASE_URL and REDIS_URL are required in GitHub Actions")
    pytest.skip("DATABASE_URL and REDIS_URL are required", allow_module_level=True)


class PauseAfterReservationRead:
    """Take the actual SQL snapshot, then gate delivery to the rebuilding worker."""
    def __init__(self, conn):
        self.conn = conn
        self.read = asyncio.Event()
        self.release = asyncio.Event()
        self.paused = False

    async def fetch(self, query, *args):
        rows = await self.conn.fetch(query, *args)
        if "estimate_micro" in query and "FROM reservations" in query and not self.paused:
            self.paused = True
            self.read.set()
            await self.release.wait()
        return rows


async def _rebuild_worker():
    # Separate OS process, actual independent Postgres/Redis connections.
    import asyncpg
    import redis.asyncio as redis_async
    from app.services.admission import rebuild_holds

    conn = await asyncpg.connect(DATABASE_URL)
    redis = redis_async.from_url(REDIS_URL, decode_responses=True)

    class Gate:
        paused = False

        async def fetch(self, query, *args):
            rows = await conn.fetch(query, *args)
            if "estimate_micro" in query and "FROM reservations" in query and not self.paused:
                self.paused = True
                print("SNAPSHOT", flush=True)
                line = await asyncio.to_thread(sys.stdin.readline)
                if line.strip() != "publish":
                    raise RuntimeError("worker barrier did not release")
            return rows

    try:
        await rebuild_holds(Gate(), redis)
        print("DONE", flush=True)
    finally:
        await redis.aclose()
        await conn.close()


@pytest.mark.parametrize("separate_process,cache_loss", [(False, False), (True, False), (True, True)], ids=["connections", "processes", "processes-cache-loss"])
@pytest.mark.asyncio
async def test_rebuild_rejects_stale_snapshot_after_other_worker_settles(caplog, separate_process, cache_loss):
    import asyncpg
    import redis.asyncio as redis_async

    from _schema import wipe_public
    from app.services.admission import (
        keys_for, month_date, month_key, rebuild_holds, reserve, settle,
        sum_holds, upsert_reservation, spent_micro, clear_hold,
    )

    # Independent connections, same tenant, actual database state and Lua.
    a = await asyncpg.connect(DATABASE_URL)
    b = None
    ra = redis_async.from_url(REDIS_URL, decode_responses=True)
    rb = redis_async.from_url(REDIS_URL, decode_responses=True)
    task = None
    process = None
    paused = PauseAfterReservationRead(a)
    try:
        await wipe_public(a)
        b = await asyncpg.connect(DATABASE_URL)
        ws = await a.fetchval(
            "INSERT INTO workspaces(name,email,api_key) VALUES ('fence',$1,$2) RETURNING id",
            f"fence-{uuid.uuid4()}@example.com", f"test-{uuid.uuid4()}",
        )
        cust = await a.fetchval(
            "INSERT INTO customers(workspace_id,external_id) VALUES ($1,'c') RETURNING id", ws
        )
        closing, surviving = uuid.uuid4(), uuid.uuid4()
        now = datetime.now(timezone.utc)
        # Spent is month-specific; the hold hash and aggregate are customer-scoped.
        previous = (month_date(now) - timedelta(days=1)).replace(day=1)
        for run, estimate, month in [(closing, 4000, previous), (surviving, 7000, month_date(now))]:
            assert await reserve(ra, str(ws), str(cust), str(run), estimate, 300, 50_000,
                                 month=month.strftime("%Y-%m")) == "ok"
            await upsert_reservation(a, workspace_id=ws, customer_id=cust, run_id=run,
                                     estimate_micro=estimate, state="reserved", fence=1, month=month)
        found = keys_for(str(ws), str(cust), month_key(now))
        assert int(await ra.get(found["held"])) == 11000
        if separate_process:
            process = await asyncio.create_subprocess_exec(
                sys.executable, __file__, "--rebuild-worker",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            assert process.pid != os.getpid()
            assert await asyncio.wait_for(process.stdout.readline(), 10) == b"SNAPSHOT\n"
        else:
            task = asyncio.create_task(rebuild_holds(paused, ra))
            await asyncio.wait_for(paused.read.wait(), 5)
        # The stale snapshot actually contains both active reservations; B closes one.
        actual = 1234
        async with b.transaction():
            await b.execute("UPDATE reservations SET state='settled' WHERE workspace_id=$1 AND run_id=$2", ws, closing)
            await b.execute(
                "INSERT INTO ledger_facts(workspace_id,run_id,customer_id,event_time,book_id,incurred_micro) VALUES ($1,$2,$3,$4,'fixture-v1',$5)",
                ws, closing, cust, now.replace(year=previous.year, month=previous.month, day=1), actual,
            )
            await b.execute(
                "INSERT INTO settlement_receipts(workspace_id,run_id,customer_id,month,actual_micro) VALUES ($1,$2,$3,$4,$5)",
                ws, closing, cust, previous, actual,
            )
        if cache_loss:
            # Model loss of this isolated customer's cache namespace, including its
            # witness. The old attempt must not be accepted after token recreation.
            await rb.delete(found["holds"], found["held"], found["exp"], found["hold_generation"])
            await reserve(rb, str(ws), str(cust), str(surviving), 7000, 300, 50_000)
        assert await settle(rb, str(ws), str(cust), str(closing), actual, month=previous.strftime("%Y-%m")) == 1
        await clear_hold(rb, str(ws), str(cust), str(closing))
        assert int(await rb.get(found["held"])) == 7000
        assert not await rb.hexists(found["holds"], str(closing))
        if separate_process:
            stdout, stderr = await asyncio.wait_for(process.communicate(b"publish\n"), 10)
            assert process.returncode == 0 and b"DONE" in stdout, stderr.decode()
            rejection = stderr.decode()
        else:
            paused.release.set()
            await asyncio.wait_for(task, 5)
            rejection = caplog.text

        # Strong oracle: held counter, hold hash, SQL active sum, spent, ledger,
        # receipt, and client-computed total. No settled hold can be resurrected.
        expected_held = await b.fetchval(
            "SELECT COALESCE(SUM(estimate_micro),0)::bigint FROM reservations WHERE workspace_id=$1 AND customer_id=$2 AND state IN ('reserved','executing','uncertain')",
            ws, cust,
        )
        assert set(await rb.hkeys(found["holds"])) == {str(surviving)}, "settled hold resurrected"
        assert await rb.zscore(found["exp"], str(closing)) is None
        assert int(await rb.get(found["held"])) == await sum_holds(rb, str(ws), str(cust)) == expected_held == 7000
        facts = await b.fetchval("SELECT SUM(incurred_micro) FROM ledger_facts WHERE workspace_id=$1", ws)
        receipts = await b.fetchval("SELECT SUM(actual_micro) FROM settlement_receipts WHERE workspace_id=$1", ws)
        assert await spent_micro(rb, str(ws), str(cust), previous.strftime("%Y-%m")) == facts == receipts == actual
        assert "stale hold snapshot rejected" in rejection
        # Replay must not add spending again.
        assert await settle(rb, str(ws), str(cust), str(closing), actual, month=previous.strftime("%Y-%m")) == 0
        assert await spent_micro(rb, str(ws), str(cust), previous.strftime("%Y-%m")) == actual
    finally:
        paused.release.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        await ra.aclose()
        await rb.aclose()
        if b is not None:
            await b.close()
        await a.close()


@pytest.mark.asyncio
async def test_all_hold_mutators_share_customer_generation_across_months():
    import redis.asyncio as redis_async
    from app.services.admission import (
        clear_hold, keys_for, reserve, reserve_full, settle, sweep_holds, write_hold,
    )
    redis = redis_async.from_url(REDIS_URL, decode_responses=True)
    try:
        ws, cust, other = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        jan = keys_for(ws, cust, "2027-01")
        feb = keys_for(ws, cust, "2027-02")
        assert jan["hold_generation"] == feb["hold_generation"]
        assert jan["hold_generation"] != keys_for(ws, other, "2027-02")["hold_generation"]
        key = jan["hold_generation"]
        tokens = []

        async def record():
            token = await redis.get(key)
            assert token and token not in tokens
            tokens.append(token)

        await reserve(redis, ws, cust, "one", 10, 300, 1000, month="2027-01")
        await record()
        await reserve_full(redis, ws, cust, "two", 10, 300, 1000, month="2027-02")
        await record()
        await write_hold(redis, ws, cust, "one", 12, "executing", 2)
        await record()
        await clear_hold(redis, ws, cust, "one")
        await record()
        await settle(redis, ws, cust, "missing", 11, month="2027-01")
        await record()
        # Expire a reserved hold deterministically, without sleeping.
        await redis.zadd(jan["exp"], {"two": 0})
        assert await sweep_holds(redis, ws, cust) == 1
        await record()
        await reserve(redis, ws, other, "unrelated", 5, 300, 1000, month="2027-02")
        assert await redis.get(key) == tokens[-1]
        assert int(await redis.get(jan["held"])) == 0
    finally:
        await redis.aclose()


@pytest.mark.asyncio
async def test_rebuild_preserves_cache_first_reservation_waiting_for_sql():
    import asyncpg
    import redis.asyncio as redis_async
    from _schema import wipe_public
    from app.services.admission import keys_for, month_date, month_key, rebuild_holds, reserve, upsert_reservation

    db = await asyncpg.connect(DATABASE_URL)
    redis = redis_async.from_url(REDIS_URL, decode_responses=True)
    try:
        await wipe_public(db)
        ws = await db.fetchval(
            "INSERT INTO workspaces(name,email,api_key) VALUES ('fence',$1,$2) RETURNING id",
            f"fence-{uuid.uuid4()}@example.com", f"test-{uuid.uuid4()}",
        )
        cust = await db.fetchval(
            "INSERT INTO customers(workspace_id,external_id) VALUES ($1,'c') RETURNING id", ws
        )
        persisted, pending = uuid.uuid4(), uuid.uuid4()
        for run, amount in [(persisted, 6000), (pending, 4000)]:
            assert await reserve(redis, str(ws), str(cust), str(run), amount, 300, 50_000) == "ok"
        await upsert_reservation(db, workspace_id=ws, customer_id=cust, run_id=persisted,
                                 estimate_micro=6000, state="reserved", fence=1, month=month_date())
        # The second Redis reserve happened before the generation was captured,
        # but its SQL row is not committed yet. Do not replace the hash with the SQL snapshot.
        found = keys_for(str(ws), str(cust), month_key())
        assert await rebuild_holds(db, redis) == 1
        assert set(await redis.hkeys(found["holds"])) == {str(persisted), str(pending)}
        assert int(await redis.get(found["held"])) == 10000
        await upsert_reservation(db, workspace_id=ws, customer_id=cust, run_id=pending,
                                 estimate_micro=4000, state="reserved", fence=1, month=month_date())
        assert await rebuild_holds(db, redis) == 2
        assert int(await redis.get(found["held"])) == 10000
    finally:
        await redis.aclose()
        await db.close()


if __name__ == '__main__' and sys.argv[1:] == ['--rebuild-worker']:
    asyncio.run(_rebuild_worker())
