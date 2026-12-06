"""Shared fixtures for backend API tests."""
from __future__ import annotations

import asyncio
import os
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.auth import hash_api_key

WS_ID = "00000000-0000-0000-0000-00000000a001"
CUST_ID = "00000000-0000-0000-0000-00000000c001"
API_KEY = "acg_live_TESTKEY"
API_KEY_HASH = hash_api_key(API_KEY)


@pytest.fixture(scope="session", autouse=True)
def _ensure_schema():
    """Live suites need 001–007 before the first INSERT; wipe tests rebuild alone."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        yield
        return

    async def _run() -> None:
        import asyncpg
        from _schema import ensure_migrated

        conn = await asyncpg.connect(url, statement_cache_size=0)
        try:
            await ensure_migrated(conn)
        finally:
            await conn.close()

    asyncio.run(_run())
    yield


@pytest.fixture
def mock_app():
    """FastAPI app with mocked asyncpg pool + Redis (no Docker required)."""
    from app.main import app

    mock_db = AsyncMock()
    mock_redis = MagicMock()

    pipe = MagicMock()
    pipe.hincrbyfloat = MagicMock(return_value=pipe)
    pipe.hincrby = MagicMock(return_value=pipe)
    pipe.expire = MagicMock(return_value=pipe)
    pipe.execute = AsyncMock(return_value=None)
    mock_redis.pipeline.return_value.__aenter__ = AsyncMock(return_value=pipe)
    mock_redis.pipeline.return_value.__aexit__ = AsyncMock(return_value=None)

    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.setex = AsyncMock(return_value=True)
    mock_redis.hget = AsyncMock(return_value="0.01")
    mock_redis.delete = AsyncMock(return_value=1)
    mock_redis.incr = AsyncMock(return_value=1)
    mock_redis.expire = AsyncMock(return_value=True)
    mock_redis.ttl = AsyncMock(return_value=60)
    mock_redis.eval = AsyncMock(return_value=["ok", 0, 0])
    mock_redis.get = AsyncMock(return_value=None)
    mock_redis.hvals = AsyncMock(return_value=[])
    mock_redis.hgetall = AsyncMock(return_value={})
    mock_redis.hset = AsyncMock(return_value=1)
    mock_redis.hdel = AsyncMock(return_value=1)
    mock_redis.zadd = AsyncMock(return_value=1)
    mock_redis.zrem = AsyncMock(return_value=1)
    mock_redis.set = AsyncMock(return_value=True)

    mock_db.fetchrow = AsyncMock(side_effect=_default_fetchrow)
    mock_db.fetchval = AsyncMock(side_effect=_default_fetchval)
    mock_db.execute = AsyncMock(return_value="OK")
    mock_conn = AsyncMock()
    mock_conn.fetchrow = mock_db.fetchrow
    mock_conn.fetchval = mock_db.fetchval
    mock_conn.fetch = mock_db.fetch
    mock_conn.execute = mock_db.execute
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=None)
    transaction.__aexit__ = AsyncMock(return_value=False)
    mock_conn.transaction = MagicMock(return_value=transaction)
    mock_db.acquire = MagicMock()
    mock_db.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_db.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    from app.deps import clear_auth_cache

    clear_auth_cache()

    app.state.db = mock_db
    app.state.redis = mock_redis
    return app, mock_db, mock_redis


def _default_fetchrow(*args, **kwargs):
    sql = args[0] if args else ""
    if "workspace_api_keys" in sql and "key_hash" in sql:
        if len(args) > 1 and args[1] == API_KEY_HASH:
            return {"id": WS_ID, "plan": "free", "name": "Test Co"}
        return None
    if "monthly_budget_usd" in sql:
        return {"id": CUST_ID, "monthly_budget_usd": Decimal("10.0000")}
    if "FROM workspaces WHERE id" in sql and "api_key" not in sql.lower():
        return {"id": WS_ID, "name": "Test Co", "email": "t@test.com", "plan": "free"}
    if "workspace_api_keys" in sql and "key_last4" in sql:
        return {"key_last4": "TKEY", "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc)}
    return None


_inserted_run_ids: set[str] = set()


def _default_fetchval(*args, **kwargs):
    sql = args[0] if args else ""
    if "COUNT(*)" in sql:
        return 0
    if "to_regclass" in sql and "reservations" in sql:
        return True
    if sql.strip() == "SELECT 1":
        return 1
    if "INSERT INTO customers" in sql:
        return CUST_ID
    if "INSERT INTO cost_events" in sql:
        run_id = args[1] if len(args) > 1 else None
        if run_id in _inserted_run_ids:
            return None
        _inserted_run_ids.add(run_id)
        return run_id
    return None


@pytest.fixture(autouse=True)
def _clear_inserted_runs():
    _inserted_run_ids.clear()
    yield
    _inserted_run_ids.clear()
