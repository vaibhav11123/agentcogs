"""Same run_id in two workspaces inserts two facts."""

from __future__ import annotations

import asyncio
import os
import time
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
if not DATABASE_URL or not REDIS_URL:
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail("DATABASE_URL and REDIS_URL required")
    pytest.skip("DATABASE_URL or REDIS_URL unset", allow_module_level=True)


def _transport(app):
    try:
        return ASGITransport(app=app, lifespan="off")
    except TypeError:
        return ASGITransport(app=app)


async def _ws(db, email: str, key: str):
    from app.auth import hash_api_key

    row = await db.fetchrow(
        """
        INSERT INTO workspaces (name, email, api_key)
        VALUES ($1,$2,$3)
        ON CONFLICT (email) DO UPDATE SET api_key = EXCLUDED.api_key
        RETURNING id
        """,
        email,
        email,
        key,
    )
    await db.execute(
        """
        INSERT INTO workspace_api_keys (workspace_id, key_hash, key_last4)
        VALUES ($1,$2,$3) ON CONFLICT (key_hash) DO NOTHING
        """,
        row["id"],
        hash_api_key(key),
        key[-4:],
    )
    cust = await db.fetchrow(
        """
        INSERT INTO customers (workspace_id, external_id, monthly_budget_usd)
        VALUES ($1,$2,$3)
        ON CONFLICT (workspace_id, external_id) DO UPDATE SET monthly_budget_usd = 100
        RETURNING id, external_id
        """,
        row["id"],
        "cust",
        100,
    )
    return row["id"], cust, key


def test_inv02_two_workspaces_one_run_id():
    async def body():
        import asyncpg
        import redis.asyncio as redis_async

        from app.deps import clear_auth_cache
        from app.main import app
        from app.services.admission import set_admissions_ready

        clear_auth_cache()
        db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=4)
        redis = redis_async.from_url(REDIS_URL, decode_responses=True)
        app.state.db = db
        app.state.redis = redis
        await set_admissions_ready(redis, True)
        try:
            ws_a, cust_a, key_a = await _ws(db, "iso-a@example.com", "acg_live_iso_a_key01")
            ws_b, cust_b, key_b = await _ws(db, "iso-b@example.com", "acg_live_iso_b_key01")
            run_id = str(uuid.uuid4())
            now = int(time.time())
            payload = {
                "run_id": run_id,
                "customer_id": "cust",
                "workflow_id": "default",
                "ts": now,
                "status": "completed",
                "total_usd": 0.2,
                "models": {},
            }
            async with AsyncClient(transport=_transport(app), base_url="http://t") as client:
                ra = await client.post(
                    "/v1/ingest",
                    headers={"Authorization": f"Bearer {key_a}"},
                    json=payload,
                )
                rb = await client.post(
                    "/v1/ingest",
                    headers={"Authorization": f"Bearer {key_b}"},
                    json=payload,
                )
            assert ra.status_code == 202
            assert rb.status_code == 202
            events = await db.fetch(
                "SELECT workspace_id, total_usd FROM cost_events WHERE id=$1",
                run_id,
            )
            assert len(events) == 2
            micros_a = await db.fetchval(
                "SELECT total_usd FROM cost_events WHERE workspace_id=$1 AND id=$2",
                ws_a,
                run_id,
            )
            # replay A
            async with AsyncClient(transport=_transport(app), base_url="http://t") as client:
                replay = await client.post(
                    "/v1/ingest",
                    headers={"Authorization": f"Bearer {key_a}"},
                    json=payload,
                )
            assert replay.status_code == 200 or replay.json().get("duplicate")
            micros_b = await db.fetchval(
                "SELECT total_usd FROM cost_events WHERE workspace_id=$1 AND id=$2",
                ws_b,
                run_id,
            )
            assert float(micros_b) == float(events[0]["total_usd"]) or float(micros_b) == 0.2
            assert float(micros_a) == 0.2
        finally:
            await db.close()
            await redis.aclose()

    asyncio.run(body())
