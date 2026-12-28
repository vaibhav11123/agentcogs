"""Redis lease. Postgres owns the row. This script owns the in-flight hold."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

_LUA = Path(__file__).resolve().parents[1] / "kernel" / "admit.lua"
_TEXT = _LUA.read_text()
RESERVE_LUA, _rest = _TEXT.split("-- SETTLE\n", 1)
SETTLE_LUA, SWEEP_LUA = _rest.split("-- SWEEP\n", 1)

log = logging.getLogger("agentcogs.admission")

LEASE_SECONDS = 300
MAX_LIFE_SECONDS = 24 * 3600
READY_KEY = "admissions:ready"


def tag_for(workspace_id: str, customer_id: str) -> str:
    return f"{{ws:{workspace_id}:cust:{customer_id}}}"


def month_key(when: datetime | None = None) -> str:
    moment = when or datetime.now(timezone.utc)
    return moment.strftime("%Y-%m")


def month_date(when: datetime | None = None):
    moment = when or datetime.now(timezone.utc)
    return moment.date().replace(day=1)


def keys_for(
    workspace_id: str, customer_id: str, month: str, run_id: str | None = None
) -> dict[str, str]:
    tag = tag_for(workspace_id, customer_id)
    out = {
        "spent": f"{tag}:spent:{month}",
        "holds": f"{tag}:holds",
        "exp": f"{tag}:exp",
        "held": f"{tag}:held",
        # Holds span months, unlike spent. Every mutator shares this fence.
        "hold_generation": f"{tag}:hold_generation",
        "tag": tag,
    }
    if run_id is not None:
        out["settled"] = f"{tag}:settled:{run_id}"
    return out


def encode_hold(estimate_micro: int, state: str, fence: int) -> str:
    return f"{int(estimate_micro)}:{state}:{int(fence)}"


def parse_hold(raw: str | None) -> tuple[int, str, int] | None:
    if raw is None:
        return None
    text = str(raw)
    parts = text.split(":")
    if len(parts) == 3:
        try:
            return int(parts[0]), parts[1], int(parts[2])
        except ValueError:
            return None
    try:
        return int(text), "reserved", 1
    except ValueError:
        return None


async def reserve(
    redis,
    workspace_id: str,
    customer_id: str,
    run_id: str,
    estimate_micro: int,
    ttl_seconds: int,
    budget_micro: int | None,
    month: str | None = None,
) -> str:
    found = keys_for(workspace_id, customer_id, month or month_key())
    budget = -1 if budget_micro is None else int(budget_micro)
    raw = await redis.eval(
        RESERVE_LUA,
        5,
        found["spent"],
        found["holds"],
        found["exp"],
        found["held"],
        found["hold_generation"],
        run_id,
        int(estimate_micro),
        int(ttl_seconds),
        budget,
        uuid4().hex,
    )
    return str(raw[0])


async def reserve_full(
    redis,
    workspace_id: str,
    customer_id: str,
    run_id: str,
    estimate_micro: int,
    ttl_seconds: int,
    budget_micro: int | None,
    month: str | None = None,
) -> tuple[str, int, int]:
    found = keys_for(workspace_id, customer_id, month or month_key())
    budget = -1 if budget_micro is None else int(budget_micro)
    raw = await redis.eval(
        RESERVE_LUA,
        5,
        found["spent"],
        found["holds"],
        found["exp"],
        found["held"],
        found["hold_generation"],
        run_id,
        int(estimate_micro),
        int(ttl_seconds),
        budget,
        uuid4().hex,
    )
    return str(raw[0]), int(raw[1]), int(raw[2])


async def settle(
    redis,
    workspace_id: str,
    customer_id: str,
    run_id: str,
    actual_micro: int,
    month: str | None = None,
) -> int:
    found = keys_for(workspace_id, customer_id, month or month_key(), run_id)
    raw = await redis.eval(
        SETTLE_LUA,
        6,
        found["spent"],
        found["holds"],
        found["exp"],
        found["settled"],
        found["held"],
        found["hold_generation"],
        int(actual_micro),
        run_id,
        uuid4().hex,
    )
    return int(raw)


async def sweep_holds(redis, workspace_id: str, customer_id: str) -> int:
    found = keys_for(workspace_id, customer_id, month_key())
    raw = await redis.eval(
        SWEEP_LUA, 4, found["holds"], found["exp"], found["held"],
        found["hold_generation"], uuid4().hex,
    )
    return int(raw)


async def spent_micro(
    redis, workspace_id: str, customer_id: str, month: str | None = None
) -> int:
    found = keys_for(workspace_id, customer_id, month or month_key())
    raw = await redis.get(found["spent"])
    return int(raw or 0)


async def set_spent(
    redis, workspace_id: str, customer_id: str, month: str, micro: int
) -> None:
    found = keys_for(workspace_id, customer_id, month)
    await redis.set(found["spent"], int(micro))


async def sum_holds(redis, workspace_id: str, customer_id: str) -> int:
    """Checkpoint 2: sum by parsing the holds hash. Atomic counter waits for checkpoint 7."""
    found = keys_for(workspace_id, customer_id, month_key())
    vals = await redis.hvals(found["holds"])
    total = 0
    for raw in vals or []:
        parsed = parse_hold(raw)
        if parsed is not None:
            total += parsed[0]
    return total


async def admissions_ready(redis) -> bool:
    try:
        return (await redis.get(READY_KEY)) == "1"
    except Exception:
        return False


async def set_admissions_ready(redis, ready: bool = True) -> None:
    if ready:
        await redis.set(READY_KEY, "1")
    else:
        await redis.delete(READY_KEY)


async def ensure_admissions_ready(db, redis) -> bool:
    """Re-arm admission when the ready flag is missing.

    The rebuild runs once, at startup. If it fails - a Redis read timeout during a
    network blip is enough - the flag stays cleared and every admission answers 503
    ADMISSION_REBUILDING until the process restarts, even though Redis never lost
    its data and Postgres has every reservation. Rebuilding from Postgres is
    idempotent, so the periodic sweep retries it whenever the flag is absent.

    Returns True when this call re-armed it.
    """
    if await admissions_ready(redis):
        return False
    try:
        await rebuild_holds(db, redis)
    except Exception:
        log.exception("admission rebuild retry failed")
        return False
    return True


# All hold mutations and generation changes happen within the same Redis operation.
# The opaque token is replaced, rather than incremented from zero, so a reset
# cannot recreate an earlier witness (ABA). It is a cache fence, not a durable
# database claim or a transaction spanning both stores.
_CLEAR_HOLD = """
redis.call('SET', KEYS[4], ARGV[2])
local raw = redis.call('HGET', KEYS[1], ARGV[1])
if raw then
  local amount = tonumber(string.match(raw, '^(%-?%d+)'))
  if amount then redis.call('DECRBY', KEYS[3], amount) end
end
redis.call('HDEL', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
"""

_WRITE_HOLD = """
redis.call('SET', KEYS[4], ARGV[5])
local raw = redis.call('HGET', KEYS[1], ARGV[1])
if raw then
  local amount = tonumber(string.match(raw, '^(%-?%d+)'))
  if amount then redis.call('DECRBY', KEYS[3], amount) end
end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
redis.call('ZADD', KEYS[2], tonumber(redis.call('TIME')[1]) + tonumber(ARGV[4]), ARGV[1])
redis.call('INCRBY', KEYS[3], tonumber(ARGV[3]))
return 1
"""


async def clear_hold(redis, workspace_id: str, customer_id: str, run_id: str) -> None:
    found = keys_for(workspace_id, customer_id, month_key())
    await redis.eval(
        _CLEAR_HOLD, 4, found["holds"], found["exp"], found["held"],
        found["hold_generation"], run_id, uuid4().hex,
    )


async def write_hold(
    redis,
    workspace_id: str,
    customer_id: str,
    run_id: str,
    estimate_micro: int,
    state: str,
    fence: int,
    lease_seconds: int = LEASE_SECONDS,
) -> None:
    found = keys_for(workspace_id, customer_id, month_key())
    await redis.eval(
        _WRITE_HOLD, 4, found["holds"], found["exp"], found["held"],
        found["hold_generation"], run_id, encode_hold(estimate_micro, state, fence),
        int(estimate_micro), int(lease_seconds), uuid4().hex,
    )


async def expire_reservations(db) -> int:
    try:
        result = await db.execute(
            """
            UPDATE reservations
            SET state = 'uncertain'
            WHERE state IN ('reserved', 'executing')
              AND created_at <= NOW() - interval '24 hours'
            """
        )
    except Exception as exc:
        if "reservations" in str(exc) and "does not exist" in str(exc):
            log.error(
                "reservations table missing; apply migrations "
                "(backend/scripts/migrate.py) then restart"
            )
            return 0
        raise
    # asyncpg returns "UPDATE N"
    try:
        return int(str(result).split()[-1])
    except Exception:
        return 0


# One atomic compare-and-publish for the whole customer hold aggregate. Existing
# live-cache holds are preserved: a reserve may have just written Redis but not
# yet committed its Postgres row. A settled marker also vetoes restoration
# (the DB row can lag a Redis settle). Redis TIME supplies a consistent expiry.
_PUBLISH_HOLDS = """
if redis.call('GET', KEYS[4]) ~= ARGV[1] then return 0 end
local expiry = tonumber(redis.call('TIME')[1]) + tonumber(ARGV[3])
for i = 5, #KEYS do
  local offset = 4 + (i - 5) * 2
  local run_id, value = ARGV[offset], ARGV[offset + 1]
  if redis.call('EXISTS', KEYS[i]) == 0 then
    local cached = redis.call('HGET', KEYS[1], run_id)
    -- Do not revert a newer cache-side mutation waiting on its SQL write.
    local old_fence = cached and tonumber(string.match(cached, ':(%-?%d+)$'))
    local new_fence = tonumber(string.match(value, ':(%-?%d+)$'))
    if not cached or (old_fence and new_fence and new_fence > old_fence) then
      redis.call('HSET', KEYS[1], run_id, value)
      redis.call('ZADD', KEYS[2], expiry, run_id)
    end
  else
    redis.call('HDEL', KEYS[1], run_id)
    redis.call('ZREM', KEYS[2], run_id)
  end
end
-- Keep the integer aggregate exact: Redis INCRBY uses signed 64-bit integers,
-- unlike arithmetic in Lua numbers.
redis.call('SET', KEYS[3], '0')
for _, raw in ipairs(redis.call('HVALS', KEYS[1])) do
  local amount = string.match(raw, '^(%-?%d+)')
  if amount then redis.call('INCRBY', KEYS[3], amount) end
end
redis.call('SET', KEYS[4], ARGV[2])
return 1
"""
MAX_REBUILD_ATTEMPTS = 4


async def rebuild_holds(db, redis) -> int:
    """Restore holds without publishing a snapshot invalidated by a live worker.

    The hold namespace is workspace/customer (not month), and every Redis
    hold mutator replaces its generation atomically with the mutation.
    Snapshot the generation BEFORE reading SQL; retry from SQL upon a failed
    publish. This protects the rebuild path, not all cross-store crash windows.
    """
    try:
        pairs = await db.fetch(
            """
            SELECT DISTINCT workspace_id, customer_id FROM reservations
            WHERE state IN ('reserved', 'executing', 'uncertain')
            """
        )
        count = 0
        for pair in pairs:
            ws_id, cust_id = pair["workspace_id"], pair["customer_id"]
            ws, cust = str(ws_id), str(cust_id)
            found = keys_for(ws, cust, month_key())
            generation = found["hold_generation"]
            for attempt in range(MAX_REBUILD_ATTEMPTS):
                await redis.set(generation, uuid4().hex, nx=True)
                observed = await redis.get(generation)
                if observed is None:
                    continue
                rows = await db.fetch(
                    """
                    SELECT run_id, estimate_micro, state, fence FROM reservations
                    WHERE workspace_id = $1 AND customer_id = $2
                      AND state IN ('reserved', 'executing', 'uncertain')
                    """,
                    ws_id, cust_id,
                )
                marker_keys = [
                    keys_for(ws, cust, month_key(), str(row["run_id"]))["settled"]
                    for row in rows
                ]
                arguments = [
                    item for row in rows for item in (
                        str(row["run_id"]),
                        encode_hold(row["estimate_micro"], row["state"], row["fence"]),
                    )
                ]
                published = await redis.eval(
                    _PUBLISH_HOLDS,
                    4 + len(marker_keys),
                    found["holds"], found["exp"], found["held"], generation,
                    *marker_keys, observed, uuid4().hex, LEASE_SECONDS, *arguments,
                )
                if int(published) == 1:
                    count += len(rows)
                    break
                log.warning("stale hold snapshot rejected (attempt %s)", attempt + 1)
            else:
                raise RuntimeError("hold rebuild exhausted generation retries")
        await set_admissions_ready(redis, True)
        return count
    except Exception as exc:
        log.exception("rebuild_holds failed")
        await set_admissions_ready(redis, False)
        if "reservations" in str(exc) and "does not exist" in str(exc):
            log.error(
                "reservations table missing; apply migrations "
                "(backend/scripts/migrate.py) then restart"
            )
        raise


async def upsert_reservation(
    db,
    *,
    workspace_id,
    run_id,
    customer_id,
    estimate_micro: int,
    state: str,
    fence: int,
    month,
) -> dict[str, Any]:
    row = await db.fetchrow(
        """
        INSERT INTO reservations
          (workspace_id, run_id, customer_id, estimate_micro, state, fence, month,
           lease_until, created_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7, NOW() + interval '300 seconds', NOW())
        ON CONFLICT (workspace_id, run_id) DO UPDATE SET
          estimate_micro = EXCLUDED.estimate_micro,
          state = EXCLUDED.state,
          fence = EXCLUDED.fence,
          month = EXCLUDED.month,
          lease_until = NOW() + interval '300 seconds'
        RETURNING *
        """,
        workspace_id,
        run_id,
        customer_id,
        int(estimate_micro),
        state,
        int(fence),
        month,
    )
    return dict(row)


async def get_reservation(db, workspace_id, run_id) -> dict[str, Any] | None:
    row = await db.fetchrow(
        """
        SELECT * FROM reservations
        WHERE workspace_id = $1 AND run_id = $2
        """,
        workspace_id,
        run_id,
    )
    return dict(row) if row else None
