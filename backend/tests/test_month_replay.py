"""Replay settles the stored month, not the replay clock."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timezone

import pytest
from httpx import ASGITransport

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


def test_inv04_february_replay_keeps_january():
    async def body():
        import asyncpg
        import redis.asyncio as redis_async

        from app.auth import hash_api_key
        from app.deps import clear_auth_cache
        from app.main import app
        from app.services.admission import keys_for, set_admissions_ready

        clear_auth_cache()
        db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=4)
        redis = redis_async.from_url(REDIS_URL, decode_responses=True)
        app.state.db = db
        app.state.redis = redis
        await set_admissions_ready(redis, True)
        key = "acg_live_month_replay01"
        try:
            ws = await db.fetchrow(
                """
                INSERT INTO workspaces (name, email, api_key)
                VALUES ('month','month@example.com',$1)
                ON CONFLICT (email) DO UPDATE SET api_key=EXCLUDED.api_key
                RETURNING id
                """,
                key,
            )
            await db.execute(
                """
                INSERT INTO workspace_api_keys (workspace_id, key_hash, key_last4)
                VALUES ($1,$2,'y01') ON CONFLICT (key_hash) DO NOTHING
                """,
                ws["id"],
                hash_api_key(key),
            )
            cust = await db.fetchrow(
                """
                INSERT INTO customers (workspace_id, external_id, monthly_budget_usd)
                VALUES ($1,'cust',100)
                ON CONFLICT (workspace_id, external_id) DO UPDATE SET monthly_budget_usd=100
                RETURNING id
                """,
                ws["id"],
            )
            run_id = str(uuid.uuid4())
            # CostEventIn rejects ts older than 30 days — bypass via direct insert then replay path
            await db.execute(
                """
                INSERT INTO cost_events
                  (id, workspace_id, customer_id, workflow_id, ts, status, total_usd)
                VALUES ($1,$2,$3,'default',$4,'completed',0.2)
                ON CONFLICT (workspace_id, id) DO NOTHING
                """,
                run_id,
                ws["id"],
                cust["id"],
                datetime(2026, 1, 15, tzinfo=timezone.utc),
            )
            book_id = await db.fetchval("SELECT book_id FROM price_books ORDER BY book_id LIMIT 1")
            await db.execute(
                """
                INSERT INTO ledger_facts
                  (workspace_id, run_id, customer_id, event_time, book_id,
                   incurred_micro, allocation_mode, lanes, calls, segments)
                VALUES ($1,$2,$3,$4,$5,200000,'none','{}'::jsonb,'[]'::jsonb,'[]'::jsonb)
                ON CONFLICT (workspace_id, run_id) DO NOTHING
                """,
                ws["id"],
                run_id,
                cust["id"],
                datetime(2026, 1, 15, tzinfo=timezone.utc),
                book_id,
            )
            # clear redis months
            for month in ("2026-01", "2026-02"):
                found = keys_for(str(ws["id"]), str(cust["id"]), month)
                await redis.delete(found["spent"], found.get("settled", f"x:{run_id}"))
                await redis.delete(f"{{ws:{ws['id']}:cust:{cust['id']}}}:settled:{run_id}")
            # Replay through duplicate path with February ts — validator may block; call _on_duplicate
            from app.models import CostEventIn
            from app.routes.ingest import _on_duplicate

            event = CostEventIn.model_construct(
                run_id=run_id,
                customer_id="cust",
                workflow_id="default",
                ts=int(datetime(2026, 2, 2, tzinfo=timezone.utc).timestamp()),
                status="completed",
                total_usd=0.2,
                models={},
                node_costs={},
                metadata={},
            )
            await _on_duplicate(
                db,
                redis,
                ws["id"],
                cust["id"],
                event,
                datetime(2026, 2, 2, tzinfo=timezone.utc),
                200000,
            )
            jan_key = keys_for(str(ws["id"]), str(cust["id"]), "2026-01")["spent"]
            feb_key = keys_for(str(ws["id"]), str(cust["id"]), "2026-02")["spent"]
            assert int(await redis.get(jan_key) or 0) == 200000
            assert int(await redis.get(feb_key) or 0) == 0
            receipt_month = await db.fetchval(
                "SELECT month FROM settlement_receipts WHERE workspace_id=$1 AND run_id=$2",
                ws["id"],
                run_id,
            )
            assert str(receipt_month) == "2026-01-01"
        finally:
            await db.close()
            await redis.aclose()

    asyncio.run(body())
