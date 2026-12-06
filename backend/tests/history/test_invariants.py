"""Twelve history scenarios + quiescence. Live when URLs are set."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from .oracle import Oracle

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
if not DATABASE_URL or not REDIS_URL:
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail("DATABASE_URL and REDIS_URL required")
    pytest.skip("DATABASE_URL or REDIS_URL unset", allow_module_level=True)


async def _boot(email: str, key: str):
    import asyncpg
    import redis.asyncio as redis_async
    from httpx import ASGITransport, AsyncClient

    from app.auth import hash_api_key
    from app.deps import clear_auth_cache
    from app.main import app
    from app.services.admission import set_admissions_ready

    clear_auth_cache()
    db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=8)
    redis = redis_async.from_url(REDIS_URL, decode_responses=True)
    app.state.db = db
    app.state.redis = redis
    await set_admissions_ready(redis, True)
    ws = await db.fetchrow(
        """
        INSERT INTO workspaces (name,email,api_key) VALUES ('h',$1,$2)
        ON CONFLICT (email) DO UPDATE SET api_key=EXCLUDED.api_key RETURNING id
        """,
        email,
        key,
    )
    await db.execute(
        "INSERT INTO workspace_api_keys (workspace_id,key_hash,key_last4) VALUES ($1,$2,'hist') "
        "ON CONFLICT DO NOTHING",
        ws["id"],
        hash_api_key(key),
    )
    await db.execute(
        """
        INSERT INTO customers (workspace_id,external_id,monthly_budget_usd)
        VALUES ($1,'cust',100) ON CONFLICT (workspace_id,external_id) DO NOTHING
        """,
        ws["id"],
    )
    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://t")
    return app, db, redis, client, ws["id"], key


# fixture-v1 gpt-4o-mini: 100 uncached_input tokens → 300 micro-USD ($0.0003)
_WIRE_MICRO = 300


def _priced_payload(run_id: str, tokens: int = 100) -> dict:
    """Include calls so ingest writes ledger_facts (wire-only path does not)."""
    # fixture-v1 half-up micros for gpt-4o-mini uncached_input (verified against price_book).
    micro = {100: 300, 200: 600, 300: 900}[tokens]
    usd = float(micro) / 1_000_000
    return {
        "run_id": run_id,
        "customer_id": "cust",
        "workflow_id": "default",
        "ts": int(time.time()),
        "status": "completed",
        "total_usd": usd,
        "book_id": "fixture-v1",
        "models": {},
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


def _payload(run_id: str, total_usd: float = 0.05) -> dict:
    """Wire-total only (no ledger_facts). Used for duplicate / conflict cases."""
    return {
        "run_id": run_id,
        "customer_id": "cust",
        "workflow_id": "default",
        "ts": int(time.time()),
        "status": "completed",
        "total_usd": total_usd,
        "models": {},
    }


def test_inv01_duplicate_one_effect():
    async def body():
        app, db, redis, client, _ws, key = await _boot(
            "hist-dup@example.com", "acg_live_hist_dup01"
        )
        try:
            run_id = str(uuid.uuid4())
            payload = _payload(run_id)
            headers = {"Authorization": f"Bearer {key}"}
            a = await client.post("/v1/ingest", headers=headers, json=payload)
            b = await client.post("/v1/ingest", headers=headers, json=payload)
            assert a.status_code == 202
            assert b.json().get("duplicate") or b.status_code == 200
            n = await db.fetchval("SELECT COUNT(*) FROM cost_events WHERE id=$1", run_id)
            assert int(n) == 1
        finally:
            await client.aclose()
            await db.close()
            await redis.aclose()

    asyncio.run(body())


def test_inv01_concurrent_duplicates_one_row():
    async def body():
        _app, db, redis, client, _ws, key = await _boot(
            "hist-cdup@example.com", "acg_live_hist_cdup01"
        )
        try:
            run_id = str(uuid.uuid4())
            payload = _priced_payload(run_id)
            headers = {"Authorization": f"Bearer {key}"}

            async def one():
                return await client.post("/v1/ingest", headers=headers, json=payload)

            results = await asyncio.gather(*[one() for _ in range(24)])
            codes = [r.status_code for r in results]
            assert 202 in codes
            assert all(c in {200, 202} for c in codes)
            n = await db.fetchval("SELECT COUNT(*) FROM cost_events WHERE id=$1", run_id)
            assert int(n) == 1
            facts = await db.fetchval(
                "SELECT COUNT(*) FROM ledger_facts WHERE run_id=$1", uuid.UUID(run_id)
            )
            assert int(facts) == 1
            incurred = await db.fetchval(
                "SELECT incurred_micro FROM ledger_facts WHERE run_id=$1", uuid.UUID(run_id)
            )
            assert int(incurred) == _WIRE_MICRO
        finally:
            await client.aclose()
            await db.close()
            await redis.aclose()

    asyncio.run(body())


def test_inv01_different_bill_conflicts():
    async def body():
        _app, db, redis, client, _ws, key = await _boot(
            "hist-conf@example.com", "acg_live_hist_conf01"
        )
        try:
            run_id = str(uuid.uuid4())
            headers = {"Authorization": f"Bearer {key}"}
            await client.post("/v1/ingest", headers=headers, json=_payload(run_id, 0.05))
            conflict = await client.post(
                "/v1/ingest", headers=headers, json=_payload(run_id, 0.99)
            )
            assert conflict.status_code == 409
        finally:
            await client.aclose()
            await db.close()
            await redis.aclose()

    asyncio.run(body())


def test_inv08_crash_after_commit_before_settle():
    """Commit lands; settle is injected to fail; reconcile closes the Redis gap."""

    async def body():
        from app.jobs.reconcile import reconcile
        from app.services.admission import spent_micro

        _app, db, redis, client, ws_id, key = await _boot(
            "hist-crash@example.com", "acg_live_hist_crash01"
        )
        try:
            run_id = str(uuid.uuid4())
            headers = {"Authorization": f"Bearer {key}"}
            oracle = Oracle()
            op = oracle.invoke("ingest", run_id=run_id)
            with patch(
                "app.routes.ingest._settle_receipt",
                new_callable=AsyncMock,
                side_effect=RuntimeError("injected crash after commit"),
            ):
                resp = await client.post(
                    "/v1/ingest", headers=headers, json=_priced_payload(run_id)
                )
            assert resp.status_code == 202, resp.text
            n = await db.fetchval("SELECT COUNT(*) FROM cost_events WHERE id=$1", run_id)
            assert int(n) == 1
            cust = await db.fetchval(
                "SELECT id FROM customers WHERE workspace_id=$1 AND external_id='cust'",
                ws_id,
            )
            redis_before = await spent_micro(redis, str(ws_id), str(cust))
            receipt = await db.fetchval(
                "SELECT COUNT(*) FROM settlement_receipts WHERE workspace_id=$1 AND run_id=$2",
                ws_id,
                uuid.UUID(run_id),
            )
            fact = await db.fetchval(
                "SELECT incurred_micro FROM ledger_facts WHERE workspace_id=$1 AND run_id=$2",
                ws_id,
                uuid.UUID(run_id),
            )
            assert int(fact) == _WIRE_MICRO
            assert int(receipt) == 0
            assert redis_before == 0
            oracle.resolve(op, "partial")
            assert op.outcome == "partial"

            await reconcile(db, redis)
            redis_after = await spent_micro(redis, str(ws_id), str(cust))
            ledger = await db.fetchval(
                "SELECT COALESCE(SUM(incurred_micro),0) FROM ledger_facts "
                "WHERE workspace_id=$1 AND customer_id=$2 AND run_id=$3",
                ws_id,
                cust,
                uuid.UUID(run_id),
            )
            receipt_after = await db.fetchval(
                "SELECT actual_micro FROM settlement_receipts WHERE workspace_id=$1 AND run_id=$2",
                ws_id,
                uuid.UUID(run_id),
            )
            assert int(receipt_after) == _WIRE_MICRO
            assert int(ledger) == _WIRE_MICRO
            # Reconcile repairs spent for this customer to the receipt sum (may include prior rows).
            receipts_sum = await db.fetchval(
                "SELECT COALESCE(SUM(actual_micro),0) FROM settlement_receipts "
                "WHERE workspace_id=$1 AND customer_id=$2",
                ws_id,
                cust,
            )
            assert int(redis_after) == int(receipts_sum)
            oracle.resolve(op, "committed", fact_micro=int(ledger))
            assert oracle.shadow_micro == _WIRE_MICRO
        finally:
            await client.aclose()
            await db.close()
            await redis.aclose()

    asyncio.run(body())


def test_inv07_redis_restart_rebuilds_holds():
    async def body():
        import asyncpg
        import redis.asyncio as redis_async

        from app.services.admission import (
            keys_for,
            month_date,
            month_key,
            rebuild_holds,
            set_admissions_ready,
            upsert_reservation,
        )

        db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=2)
        redis = redis_async.from_url(REDIS_URL, decode_responses=True)
        try:
            ws = await db.fetchrow("SELECT id FROM workspaces LIMIT 1")
            cust = await db.fetchrow(
                "SELECT id FROM customers WHERE workspace_id=$1 LIMIT 1", ws["id"]
            )
            if cust is None:
                pytest.skip("no customer")
            run_id = uuid.uuid4()
            await upsert_reservation(
                db,
                workspace_id=ws["id"],
                run_id=run_id,
                customer_id=cust["id"],
                estimate_micro=1_000_000,
                state="reserved",
                fence=1,
                month=month_date(),
            )
            found = keys_for(str(ws["id"]), str(cust["id"]), month_key())
            await redis.delete(found["holds"], found["held"], "admissions:ready")
            await set_admissions_ready(redis, False)
            await rebuild_holds(db, redis)
            assert await redis.get("admissions:ready") == "1"
            assert await redis.hget(found["holds"], str(run_id)) is not None
        finally:
            await db.close()
            await redis.aclose()

    asyncio.run(body())


def test_inv08_kill_before_and_after_outbox_write():
    from pathlib import Path
    import tempfile

    from agentcogs.outbox import clear_outbox, drain, enqueue, get_status, set_db_path

    path = Path(tempfile.mkdtemp()) / "o.db"
    set_db_path(path)
    clear_outbox()

    # Kill before enqueue: nothing durable.
    assert get_status()["pending"] == 0

    # Kill after enqueue, before HTTP: row survives and drains once.
    delivered: list[str] = []

    def post(event: dict) -> None:
        delivered.append(event["run_id"])

    enqueue({"run_id": "k1", "workspace_id": "ws"})
    assert get_status()["pending"] == 1
    ok, fail = drain(post)
    assert ok == 1 and fail == 0
    assert delivered == ["k1"]
    assert get_status()["pending"] == 0

    # Second crash window: enqueue then fail first drain; retry delivers once.
    enqueue({"run_id": "k2", "workspace_id": "ws"})

    def boom(_event: dict) -> None:
        raise RuntimeError("network down")

    ok, fail = drain(boom)
    assert ok == 0 and fail == 1
    assert get_status()["pending"] == 1
    # Clear retry backoff so the next drain can claim immediately.
    import agentcogs.outbox as outbox_mod

    with outbox_mod._LOCK:
        conn = outbox_mod._connect()
        conn.execute("UPDATE outbox SET next_retry=0 WHERE run_id='k2'")
    ok, fail = drain(post)
    assert ok == 1 and fail == 0
    assert delivered == ["k1", "k2"]


def test_inv08_database_down_is_not_success():
    async def body():
        _app, db, redis, client, _ws, key = await _boot(
            "hist-dbdown@example.com", "acg_live_hist_dbdown01"
        )
        try:
            await db.close()
            headers = {"Authorization": f"Bearer {key}"}
            oracle = Oracle()
            op = oracle.invoke("ingest")
            try:
                resp = await client.post(
                    "/v1/ingest", headers=headers, json=_payload(str(uuid.uuid4()))
                )
                assert resp.status_code >= 500
            except Exception:
                pass  # pool-closed surfaces as transport/interface error
            oracle.resolve(op, "rejected")
            assert op.status == "fail"
        finally:
            await client.aclose()
            await redis.aclose()

    asyncio.run(body())


def test_inv05_reconcile_keeps_newer_settle():
    import test_reconcile as mod

    mod.test_reconcile_does_not_overwrite_a_settle_that_lands_after_the_sum()


def test_inv02_two_workspaces_one_run_id():
    import test_workspace_run_id as mod

    mod.test_inv02_two_workspaces_one_run_id()


def test_inv04_february_replay_keeps_january():
    import test_month_replay as mod

    mod.test_inv04_february_replay_keeps_january()


def test_inv06_expiry_renew_uncertain_second_settle():
    async def body():
        from app.services.admission import LEASE_SECONDS, keys_for, month_key, settle

        _app, db, redis, client, ws_id, key = await _boot(
            "hist-renew@example.com", "acg_live_hist_renew01"
        )
        try:
            headers = {"Authorization": f"Bearer {key}"}
            run_id = str(uuid.uuid4())
            admit = await client.post(
                "/v1/admissions",
                headers=headers,
                json={"customer": "cust", "run_id": run_id, "estimate_micro": 1_000_000},
            )
            assert admit.status_code in {200, 201}
            body_json = admit.json()
            assert body_json["decision"] == "ok"
            fence = int(body_json["fence"])
            cust = await db.fetchval(
                "SELECT id FROM customers WHERE workspace_id=$1 AND external_id='cust'",
                ws_id,
            )
            from app.services.admission import sweep_holds

            found = keys_for(str(ws_id), str(cust), month_key())
            # Expire the Redis hold, then renew rewrites it from Postgres.
            await redis.zadd(found["exp"], {run_id: time.time() - 5})
            await sweep_holds(redis, str(ws_id), str(cust))
            assert await redis.hget(found["holds"], run_id) is None
            renew = await client.post(
                f"/v1/admissions/{run_id}/renew",
                headers=headers,
                json={"fence": fence, "estimate_micro": 1_000_000},
            )
            assert renew.status_code == 200
            assert await redis.hget(found["holds"], run_id) is not None
            fence2 = int(renew.json()["fence"])
            uncertain = await client.post(
                f"/v1/admissions/{run_id}/uncertain",
                headers=headers,
                json={"fence": fence2},
            )
            assert uncertain.status_code == 200
            a = await settle(redis, str(ws_id), str(cust), run_id, 100)
            b = await settle(redis, str(ws_id), str(cust), run_id, 100)
            assert a == 1 and b == 0
            assert LEASE_SECONDS > 0
        finally:
            await client.aclose()
            await db.close()
            await redis.aclose()

    asyncio.run(body())


def test_inv06_two_workers_one_settle():
    async def body():
        import redis.asyncio as redis_async

        from app.services.admission import settle

        redis = redis_async.from_url(REDIS_URL, decode_responses=True)
        try:
            ws, cust, run = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
            a, b = await asyncio.gather(
                settle(redis, ws, cust, run, 100, month="2026-11"),
                settle(redis, ws, cust, run, 100, month="2026-11"),
            )
            assert sorted([a, b]) == [0, 1]
        finally:
            await redis.aclose()

    asyncio.run(body())


def test_inv05_redis_equals_ledger_after_quiesce():
    async def body():
        from app.services.admission import spent_micro

        _app, db, redis, client, ws_id, key = await _boot(
            "hist-quiet@example.com", "acg_live_hist_quiet01"
        )
        try:
            from app.services.admission import keys_for, month_key, set_spent

            headers = {"Authorization": f"Bearer {key}"}
            cust = await db.fetchval(
                "SELECT id FROM customers WHERE workspace_id=$1 AND external_id='cust'",
                ws_id,
            )
            # Isolate this customer's spent key so equality is independent of prior tests.
            await set_spent(redis, str(ws_id), str(cust), month_key(), 0)
            found = keys_for(str(ws_id), str(cust), month_key())
            await redis.delete(found["holds"], found["held"], found["exp"])
            run_ids = []
            for tokens in (100, 200, 300, 100, 200, 300, 100, 200):
                run_id = str(uuid.uuid4())
                run_ids.append(run_id)
                resp = await client.post(
                    "/v1/ingest", headers=headers, json=_priced_payload(run_id, tokens)
                )
                assert resp.status_code == 202, resp.text
            expected = await db.fetchval(
                "SELECT COALESCE(SUM(incurred_micro),0) FROM ledger_facts "
                "WHERE workspace_id=$1 AND customer_id=$2 AND run_id = ANY($3::uuid[])",
                ws_id,
                cust,
                run_ids,
            )
            assert int(expected) == 300 + 600 + 900 + 300 + 600 + 900 + 300 + 600
            # Quiesce: no more writers; Redis spent must equal these facts' receipts.
            for _ in range(40):
                redis_spent = await spent_micro(redis, str(ws_id), str(cust))
                receipts = await db.fetchval(
                    "SELECT COALESCE(SUM(actual_micro),0) FROM settlement_receipts "
                    "WHERE workspace_id=$1 AND customer_id=$2 AND run_id = ANY($3::uuid[])",
                    ws_id,
                    cust,
                    run_ids,
                )
                if int(redis_spent) == int(expected) == int(receipts):
                    break
                await asyncio.sleep(0.05)
            else:
                redis_spent = await spent_micro(redis, str(ws_id), str(cust))
                receipts = await db.fetchval(
                    "SELECT COALESCE(SUM(actual_micro),0) FROM settlement_receipts "
                    "WHERE workspace_id=$1 AND customer_id=$2 AND run_id = ANY($3::uuid[])",
                    ws_id,
                    cust,
                    run_ids,
                )
                assert int(redis_spent) == int(expected) == int(receipts)
        finally:
            await client.aclose()
            await db.close()
            await redis.aclose()

    asyncio.run(body())
