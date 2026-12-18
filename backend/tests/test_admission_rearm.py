"""A transient failure must not close admission until the process restarts.

Found by stalling the API's Redis connection for six seconds mid-ingest: the
startup rebuild timed out on its final write, left the ready flag cleared, and
admission answered 503 ADMISSION_REBUILDING for the rest of the process's life
even after the path healed. Accounting stayed exact throughout.

These tests drive the same path the process uses: the rebuild that fails, then
the periodic sweep that has to notice and re-arm.
"""

from __future__ import annotations

import pytest

from app.jobs.reconcile import reconcile
from app.services import admission
from app.services.admission import admissions_ready, rebuild_holds


class FakeRedis:
    """Enough of the Redis surface for rebuild_holds, with a fault switch."""

    def __init__(self, fail_sets: int = 0):
        self.store: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.fail_sets = fail_sets
        self.set_calls = 0

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value):
        self.set_calls += 1
        if self.fail_sets > 0:
            self.fail_sets -= 1
            raise TimeoutError("Timeout reading from 127.0.0.1:6379")
        self.store[key] = str(value)
        return True

    async def delete(self, key):
        self.store.pop(key, None)

    async def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[str(field)] = str(value)

    async def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update({str(k): float(v) for k, v in mapping.items()})

    async def hget(self, key, field):
        return self.hashes.get(key, {}).get(str(field))

    async def hkeys(self, key):
        return list(self.hashes.get(key, {}))

    async def hdel(self, key, field):
        self.hashes.get(key, {}).pop(str(field), None)

    async def zrem(self, key, member):
        self.zsets.get(key, {}).pop(str(member), None)

    async def decrby(self, key, amount):
        self.store[key] = str(int(self.store.get(key, 0)) - int(amount))


class FakeDB:
    """No reservations and no ledger: the rebuild has nothing to restore."""

    def __init__(self):
        self.queries: list[str] = []

    async def fetch(self, query, *args):
        self.queries.append(" ".join(query.split())[:60])
        return []

    async def fetchval(self, query, *args):
        return None

    async def execute(self, query, *args):
        return "OK"


@pytest.mark.asyncio
async def test_failed_rebuild_is_re_armed_by_the_sweep():
    """The regression: a rebuild that times out used to leave admission closed."""
    db = FakeDB()
    redis = FakeRedis(fail_sets=1)

    with pytest.raises(TimeoutError):
        await rebuild_holds(db, redis)
    assert await admissions_ready(redis) is False, "a failed rebuild must fail closed"

    result = await reconcile(db, redis)
    assert result.get("rearmed") is True, "the sweep did not re-arm admission"
    assert await admissions_ready(redis) is True, "admission stayed closed after the sweep"


@pytest.mark.asyncio
async def test_sweep_leaves_a_ready_admission_alone():
    db = FakeDB()
    redis = FakeRedis()
    await admission.set_admissions_ready(redis, True)

    result = await reconcile(db, redis)
    assert result.get("rearmed") is False
    assert await admissions_ready(redis) is True


@pytest.mark.asyncio
async def test_sweep_retries_again_when_the_retry_also_fails():
    """A second failure must not wedge the flag: the next sweep tries again."""
    db = FakeDB()
    redis = FakeRedis(fail_sets=2)  # the next two rebuild writes fail, then it works

    assert (await reconcile(db, redis)).get("rearmed") is False
    assert (await reconcile(db, redis)).get("rearmed") is False
    assert await admissions_ready(redis) is False
    assert (await reconcile(db, redis)).get("rearmed") is True
    assert await admissions_ready(redis) is True
