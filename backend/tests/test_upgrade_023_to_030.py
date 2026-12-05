"""Upgrade a populated 0.2.3-shaped schema and keep totals.

Audit checklist (assert or not present):
- cost_events PK becomes (workspace_id, id)
- anomalies FK (workspace_id, cost_event_id)
- ON CONFLICT sites use (workspace_id, id)
- ledger_facts still (workspace_id, run_id)
- Redis key names unchanged (tag includes workspace)
- outbox carries workspace (SDK)
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if not DATABASE_URL:
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail("DATABASE_URL required")
    pytest.skip("DATABASE_URL unset", allow_module_level=True)


def test_upgrade_keeps_totals():
    async def body():
        import asyncpg

        conn = await asyncpg.connect(DATABASE_URL, statement_cache_size=0)
        try:
            # Ensure baseline migrations applied; then seed as 0.2.3 would.
            ws = await conn.fetchrow(
                """
                INSERT INTO workspaces (name, email, api_key)
                VALUES ('up','upgrade@example.com','acg_live_upgrade_key01')
                ON CONFLICT (email) DO UPDATE SET name='up'
                RETURNING id
                """
            )
            cust = await conn.fetchrow(
                """
                INSERT INTO customers (workspace_id, external_id)
                VALUES ($1,'up_cust')
                ON CONFLICT (workspace_id, external_id) DO UPDATE SET external_id='up_cust'
                RETURNING id
                """,
                ws["id"],
            )
            book_id = await conn.fetchval("SELECT book_id FROM price_books ORDER BY book_id LIMIT 1")
            ids = [str(uuid.uuid4()), str(uuid.uuid4())]
            for i, rid in enumerate(ids):
                await conn.execute(
                    """
                    INSERT INTO cost_events
                      (id, workspace_id, customer_id, workflow_id, ts, status, total_usd)
                    VALUES ($1,$2,$3,'default',NOW(),'completed',$4)
                    ON CONFLICT DO NOTHING
                    """,
                    rid,
                    ws["id"],
                    cust["id"],
                    0.1 * (i + 1),
                )
                await conn.execute(
                    """
                    INSERT INTO ledger_facts
                      (workspace_id, run_id, customer_id, event_time, book_id,
                       incurred_micro, allocation_mode, lanes, calls, segments)
                    VALUES ($1,$2,$3,NOW(),$4,$5,'none','{}'::jsonb,'[]'::jsonb,'[]'::jsonb)
                    ON CONFLICT (workspace_id, run_id) DO NOTHING
                    """,
                    ws["id"],
                    rid,
                    cust["id"],
                    book_id,
                    int(0.1 * (i + 1) * 1_000_000),
                )
            await conn.execute(
                """
                INSERT INTO anomalies (workspace_id, cost_event_id, customer_id, z_score)
                VALUES ($1,$2,$3,3.0)
                ON CONFLICT DO NOTHING
                """,
                ws["id"],
                ids[0],
                cust["id"],
            )
            before_events = await conn.fetchval("SELECT COUNT(*) FROM cost_events WHERE workspace_id=$1", ws["id"])
            before_facts = await conn.fetchval("SELECT COUNT(*) FROM ledger_facts WHERE workspace_id=$1", ws["id"])
            before_anom = await conn.fetchval("SELECT COUNT(*) FROM anomalies WHERE workspace_id=$1", ws["id"])
            before_micro = await conn.fetchval(
                "SELECT COALESCE(SUM(incurred_micro),0) FROM ledger_facts WHERE workspace_id=$1",
                ws["id"],
            )

            # Apply 007 if not yet
            sql = (Path(__file__).resolve().parents[1] / "migrations/versions/007_workspace_run_key.sql").read_text()
            await conn.execute(sql)
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    filename TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            await conn.execute(
                "INSERT INTO schema_migrations (filename) VALUES ('007_workspace_run_key.sql') ON CONFLICT DO NOTHING"
            )

            after_events = await conn.fetchval("SELECT COUNT(*) FROM cost_events WHERE workspace_id=$1", ws["id"])
            after_facts = await conn.fetchval("SELECT COUNT(*) FROM ledger_facts WHERE workspace_id=$1", ws["id"])
            after_anom = await conn.fetchval("SELECT COUNT(*) FROM anomalies WHERE workspace_id=$1", ws["id"])
            after_micro = await conn.fetchval(
                "SELECT COALESCE(SUM(incurred_micro),0) FROM ledger_facts WHERE workspace_id=$1",
                ws["id"],
            )
            assert after_events == before_events
            assert after_facts == before_facts
            assert after_anom == before_anom
            assert int(after_micro) == int(before_micro)

            pk = await conn.fetchval(
                """
                SELECT pg_get_constraintdef(oid) FROM pg_constraint
                WHERE conrelid='cost_events'::regclass AND contype='p'
                """
            )
            assert "workspace_id" in pk
            # anomaly still joins
            joined = await conn.fetchval(
                """
                SELECT COUNT(*) FROM anomalies a
                JOIN cost_events e ON e.workspace_id=a.workspace_id AND e.id=a.cost_event_id
                WHERE a.workspace_id=$1
                """,
                ws["id"],
            )
            assert int(joined) >= 1
            # second apply is no-op
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(body())
