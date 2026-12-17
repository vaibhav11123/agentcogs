"""Admission lifecycle against real Redis and Postgres."""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
if not DATABASE_URL or not REDIS_URL:
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail("DATABASE_URL and REDIS_URL are required in GitHub Actions")
    pytest.skip("DATABASE_URL or REDIS_URL unset", allow_module_level=True)

API_KEY = "acg_live_lifecycle01"
CUSTOMER = "cust_lifecycle"


async def _seed(db):
    from app.auth import hash_api_key

    api_key = API_KEY
    row = await db.fetchrow(
        """
        INSERT INTO workspaces (name, email, api_key, budget_enforce)
        VALUES ($1, $2, $3, TRUE)
        ON CONFLICT (email) DO UPDATE SET budget_enforce = TRUE, api_key = EXCLUDED.api_key
        RETURNING id
        """,
        "lifecycle",
        "lifecycle@example.com",
        api_key,
    )
    ws_id = row["id"]
    await db.execute(
        """
        INSERT INTO workspace_api_keys (workspace_id, key_hash, key_last4)
        VALUES ($1, $2, $3)
        ON CONFLICT (key_hash) DO NOTHING
        """,
        ws_id,
        hash_api_key(api_key),
        "e01",
    )
    cust = await db.fetchrow(
        """
        INSERT INTO customers (workspace_id, external_id, monthly_budget_usd)
        VALUES ($1, $2, $3)
        ON CONFLICT (workspace_id, external_id) DO UPDATE
          SET monthly_budget_usd = EXCLUDED.monthly_budget_usd
        RETURNING id
        """,
        ws_id,
        CUSTOMER,
        100,
    )
    return ws_id, cust["id"]


async def _open():
    import asyncpg
    import redis.asyncio as redis_async

    from app.deps import clear_auth_cache
    from app.main import app
    from app.services.admission import set_admissions_ready

    clear_auth_cache()
    db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    redis = redis_async.from_url(REDIS_URL, decode_responses=True)
    app.state.db = db
    app.state.redis = redis
    ws_id, cust_id = await _seed(db)
    await set_admissions_ready(redis, True)
    return app, db, redis, ws_id, cust_id


async def _close(db, redis):
    await db.close()
    await redis.aclose()


def _transport(app):
    try:
        return ASGITransport(app=app, lifespan="off")
    except TypeError:
        return ASGITransport(app=app)


def test_two_estimates_past_cap_one_busy():
    async def body():
        from app.services.admission import keys_for, month_key

        app, db, redis, ws_id, cust_id = await _open()
        try:
            found = keys_for(str(ws_id), str(cust_id), month_key())
            await redis.delete(
                found["spent"], found["holds"], found["exp"], found["held"]
            )
            headers = {"Authorization": f"Bearer {API_KEY}"}
            r1 = str(uuid.uuid4())
            r2 = str(uuid.uuid4())

            async with AsyncClient(transport=_transport(app), base_url="http://test") as client:
                async def one(run_id):
                    return await client.post(
                        "/v1/admissions",
                        headers=headers,
                        json={
                            "customer": CUSTOMER,
                            "run_id": run_id,
                            "estimate_micro": 60_000_000,
                        },
                    )

                a, b = await asyncio.gather(one(r1), one(r2))
            codes = sorted([a.status_code, b.status_code])
            decisions = sorted([a.json()["decision"], b.json()["decision"]])
            assert codes == [200, 201]
            assert decisions == ["busy", "ok"]
            ok = a if a.json()["decision"] == "ok" else b
            busy = b if a.json()["decision"] == "ok" else a
            assert ok.status_code == 201
            assert busy.status_code == 200
            hold = await redis.hget(found["holds"], ok.json()["run_id"])
            assert hold is not None
            missing = await redis.hget(found["holds"], busy.json()["run_id"])
            assert missing is None
            row = await db.fetchrow(
                "SELECT state, estimate_micro FROM reservations "
                "WHERE workspace_id=$1 AND run_id=$2",
                ws_id,
                uuid.UUID(ok.json()["run_id"]),
            )
            assert row["state"] == "reserved"
            assert int(row["estimate_micro"]) == 60_000_000
        finally:
            await _close(db, redis)

    asyncio.run(body())


def test_busy_when_holds_block_new_estimate():
    async def body():
        from app.services.admission import encode_hold, keys_for, month_key, write_hold

        app, db, redis, ws_id, cust_id = await _open()
        try:
            found = keys_for(str(ws_id), str(cust_id), month_key())
            await redis.delete(found["spent"], found["holds"], found["exp"], found["held"])
            await redis.set(found["spent"], 60_000_000)
            prior = str(uuid.uuid4())
            await write_hold(
                redis, str(ws_id), str(cust_id), prior, 35_000_000, "reserved", 1
            )
            headers = {"Authorization": f"Bearer {API_KEY}"}
            async with AsyncClient(transport=_transport(app), base_url="http://test") as client:
                resp = await client.post(
                    "/v1/admissions",
                    headers=headers,
                    json={
                        "customer": CUSTOMER,
                        "run_id": str(uuid.uuid4()),
                        "estimate_micro": 40_000_000,
                    },
                )
            assert resp.status_code == 200
            assert resp.json()["decision"] == "busy"
            assert await redis.hget(found["holds"], prior) == encode_hold(
                35_000_000, "reserved", 1
            )
        finally:
            await _close(db, redis)

    asyncio.run(body())


def test_rebuild_gate_and_restore():
    async def body():
        from app.services.admission import (
            keys_for,
            month_date,
            month_key,
            rebuild_holds,
            set_admissions_ready,
            upsert_reservation,
        )

        app, db, redis, ws_id, cust_id = await _open()
        try:
            found = keys_for(str(ws_id), str(cust_id), month_key())
            await redis.delete(
                found["spent"], found["holds"], found["exp"], found["held"], "admissions:ready"
            )
            await redis.set(found["spent"], 60_000_000)
            run_id = uuid.uuid4()
            await upsert_reservation(
                db,
                workspace_id=ws_id,
                run_id=run_id,
                customer_id=cust_id,
                estimate_micro=35_000_000,
                state="reserved",
                fence=1,
                month=month_date(),
            )
            await set_admissions_ready(redis, False)
            headers = {"Authorization": f"Bearer {API_KEY}"}
            async with AsyncClient(transport=_transport(app), base_url="http://test") as client:
                blocked = await client.post(
                    "/v1/admissions",
                    headers=headers,
                    json={
                        "customer": CUSTOMER,
                        "run_id": str(uuid.uuid4()),
                        "estimate_micro": 40_000_000,
                    },
                )
                assert blocked.status_code == 503
                assert blocked.json()["detail"] == "ADMISSION_REBUILDING"
                await rebuild_holds(db, redis)
                after = await client.post(
                    "/v1/admissions",
                    headers=headers,
                    json={
                        "customer": CUSTOMER,
                        "run_id": str(uuid.uuid4()),
                        "estimate_micro": 40_000_000,
                    },
                )
            assert after.status_code == 200
            assert after.json()["decision"] == "busy"
            assert await redis.hget(found["holds"], str(run_id)) is not None
        finally:
            await _close(db, redis)

    asyncio.run(body())


def test_renew_idempotent_and_stale_fence():
    async def body():
        from app.services.admission import keys_for, month_key

        app, db, redis, ws_id, cust_id = await _open()
        try:
            found = keys_for(str(ws_id), str(cust_id), month_key())
            await redis.delete(found["spent"], found["holds"], found["exp"], found["held"])
            headers = {"Authorization": f"Bearer {API_KEY}"}
            run_id = str(uuid.uuid4())
            async with AsyncClient(transport=_transport(app), base_url="http://test") as client:
                first = await client.post(
                    "/v1/admissions",
                    headers=headers,
                    json={
                        "customer": CUSTOMER,
                        "run_id": run_id,
                        "estimate_micro": 60_000_000,
                    },
                )
                assert first.status_code == 201
                fence = first.json()["fence"]
                again = await client.post(
                    "/v1/admissions",
                    headers=headers,
                    json={
                        "customer": CUSTOMER,
                        "run_id": run_id,
                        "estimate_micro": 60_000_000,
                    },
                )
                assert again.status_code == 200
                assert again.json()["fence"] == fence
                conflict = await client.post(
                    "/v1/admissions",
                    headers=headers,
                    json={
                        "customer": CUSTOMER,
                        "run_id": run_id,
                        "estimate_micro": 50_000_000,
                    },
                )
                assert conflict.status_code == 409
                assert conflict.json()["detail"] == "ESTIMATE_CONFLICT"
                exec_renew = await client.post(
                    f"/v1/admissions/{run_id}/renew",
                    headers=headers,
                    json={
                        "fence": fence,
                        "estimate_micro": 60_000_000,
                        "phase": "executing",
                    },
                )
                assert exec_renew.status_code == 200
                assert exec_renew.json()["state"] == "executing"
                assert exec_renew.json()["fence"] == fence + 1
                stale = await client.post(
                    f"/v1/admissions/{run_id}/release",
                    headers=headers,
                    json={"fence": fence},
                )
                assert stale.status_code == 409
                assert stale.json()["detail"] == "STALE_FENCE"
                good = await client.post(
                    f"/v1/admissions/{run_id}/renew",
                    headers=headers,
                    json={
                        "fence": fence + 1,
                        "estimate_micro": 60_000_000,
                        "phase": "executing",
                    },
                )
                assert good.json()["fence"] == fence + 2
                holds = await redis.hgetall(found["holds"])
                assert len(holds) == 1
                assert run_id in holds
        finally:
            await _close(db, redis)

    asyncio.run(body())


def test_release_and_uncertain():
    async def body():
        from app.services.admission import keys_for, month_key

        app, db, redis, ws_id, cust_id = await _open()
        try:
            found = keys_for(str(ws_id), str(cust_id), month_key())
            await redis.delete(found["spent"], found["holds"], found["exp"], found["held"])
            headers = {"Authorization": f"Bearer {API_KEY}"}
            run_id = str(uuid.uuid4())
            async with AsyncClient(transport=_transport(app), base_url="http://test") as client:
                first = await client.post(
                    "/v1/admissions",
                    headers=headers,
                    json={
                        "customer": CUSTOMER,
                        "run_id": run_id,
                        "estimate_micro": 10_000_000,
                    },
                )
                fence = first.json()["fence"]
                unc = await client.post(
                    f"/v1/admissions/{run_id}/uncertain",
                    headers=headers,
                    json={"fence": fence},
                )
                assert unc.status_code == 200
                assert unc.json()["state"] == "uncertain"
                assert await redis.hget(found["holds"], run_id) is not None
                run2 = str(uuid.uuid4())
                second = await client.post(
                    "/v1/admissions",
                    headers=headers,
                    json={
                        "customer": CUSTOMER,
                        "run_id": run2,
                        "estimate_micro": 10_000_000,
                    },
                )
                fence2 = second.json()["fence"]
                rel = await client.post(
                    f"/v1/admissions/{run2}/release",
                    headers=headers,
                    json={"fence": fence2},
                )
                assert rel.status_code == 200
                assert rel.json()["state"] == "released"
                assert await redis.hget(found["holds"], run2) is None
        finally:
            await _close(db, redis)

    asyncio.run(body())



def test_crashed_hold_survives_redis_loss_and_settles_without_drift():
    """A hold is open when Redis disappears. Postgres rebuilds it, the run settles,
    and the ledger, the receipt, and the spent counter all agree afterwards."""

    async def body():
        import time

        from app.services.admission import (
            keys_for,
            month_key,
            parse_hold,
            rebuild_holds,
            set_admissions_ready,
            spent_micro,
        )

        app, db, redis, ws_id, _cust_id = await _open()
        try:
            # A customer of this test's own, so holds from other tests do not move it.
            crash_customer = "cust_crash"
            cust_id = await db.fetchval(
                """
                INSERT INTO customers (workspace_id, external_id, display_name, monthly_budget_usd)
                VALUES ($1, $2, $2, 1.0)
                ON CONFLICT (workspace_id, external_id) DO UPDATE
                  SET monthly_budget_usd = EXCLUDED.monthly_budget_usd
                RETURNING id
                """,
                ws_id,
                crash_customer,
            )
            found = keys_for(str(ws_id), str(cust_id), month_key())
            await redis.delete(
                found["spent"], found["holds"], found["exp"], found["held"], "admissions:ready"
            )
            await set_admissions_ready(redis, True)

            run_id = str(uuid.uuid4())
            tokens = 2_000
            actual_micro = tokens * 3  # fixture-v1 uncached input: 3 micro per token
            estimate_micro = 10_000
            headers = {"Authorization": f"Bearer {API_KEY}"}
            async with AsyncClient(transport=_transport(app), base_url="http://test") as client:
                admitted = await client.post(
                    "/v1/admissions",
                    headers=headers,
                    json={
                        "customer": crash_customer,
                        "run_id": run_id,
                        "estimate_micro": estimate_micro,
                    },
                )
                assert admitted.status_code == 201, admitted.text
                assert admitted.json()["decision"] == "ok"
                fence = admitted.json()["fence"]
                held = parse_hold(await redis.hget(found["holds"], run_id))
                assert held is not None and held[0] == estimate_micro

                # Redis comes back empty: the hold and the ready flag are gone.
                await redis.delete(
                    found["spent"], found["holds"], found["exp"], found["held"], "admissions:ready"
                )
                blocked = await client.post(
                    "/v1/admissions",
                    headers=headers,
                    json={
                        "customer": crash_customer,
                        "run_id": str(uuid.uuid4()),
                        "estimate_micro": estimate_micro,
                    },
                )
                assert blocked.status_code == 503
                assert blocked.json()["detail"] == "ADMISSION_REBUILDING"

                assert await rebuild_holds(db, redis) >= 1
                restored = parse_hold(await redis.hget(found["holds"], run_id))
                assert restored is not None and restored[0] == estimate_micro

                posted = await client.post(
                    "/v1/ingest",
                    headers=headers,
                    json={
                        "run_id": run_id,
                        "customer_id": crash_customer,
                        "workflow_id": "crash",
                        "ts": int(time.time()),
                        "status": "completed",
                        "total_usd": actual_micro / 1_000_000,
                        "book_id": "fixture-v1",
                        "fence": fence,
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
                    },
                )
                assert posted.status_code == 202, posted.text

            state = await db.fetchval(
                "SELECT state FROM reservations WHERE workspace_id = $1 AND run_id = $2",
                ws_id,
                uuid.UUID(run_id),
            )
            assert state == "settled"
            assert await redis.hget(found["holds"], run_id) is None
            assert int(await redis.get(found["held"]) or 0) == 0
            assert await spent_micro(redis, str(ws_id), str(cust_id)) == actual_micro

            ledger_micro = await db.fetchval(
                """
                SELECT COALESCE(SUM(incurred_micro), 0) FROM ledger_facts
                WHERE workspace_id = $1 AND customer_id = $2
                """,
                ws_id,
                cust_id,
            )
            receipts_micro = await db.fetchval(
                """
                SELECT COALESCE(SUM(actual_micro), 0) FROM settlement_receipts
                WHERE workspace_id = $1 AND customer_id = $2
                """,
                ws_id,
                cust_id,
            )
            assert ledger_micro == actual_micro
            assert receipts_micro == actual_micro
        finally:
            await _close(db, redis)

    asyncio.run(body())
