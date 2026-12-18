"""Redis lease. Postgres owns the row. This script owns the in-flight hold."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
        4,
        found["spent"],
        found["holds"],
        found["exp"],
        found["held"],
        run_id,
        int(estimate_micro),
        int(ttl_seconds),
        budget,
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
        4,
        found["spent"],
        found["holds"],
        found["exp"],
        found["held"],
        run_id,
        int(estimate_micro),
        int(ttl_seconds),
        budget,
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
        5,
        found["spent"],
        found["holds"],
        found["exp"],
        found["settled"],
        found["held"],
        int(actual_micro),
        run_id,
    )
    return int(raw)


async def sweep_holds(redis, workspace_id: str, customer_id: str) -> int:
    found = keys_for(workspace_id, customer_id, month_key())
    raw = await redis.eval(SWEEP_LUA, 3, found["holds"], found["exp"], found["held"])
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


async def clear_hold(redis, workspace_id: str, customer_id: str, run_id: str) -> None:
    found = keys_for(workspace_id, customer_id, month_key())
    raw = await redis.hget(found["holds"], run_id)
    parsed = parse_hold(raw)
    await redis.hdel(found["holds"], run_id)
    await redis.zrem(found["exp"], run_id)
    if parsed is not None:
        await redis.decrby(found["held"], parsed[0])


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
    prior = parse_hold(await redis.hget(found["holds"], run_id))
    if prior is not None:
        await redis.decrby(found["held"], prior[0])
    await redis.hset(
        found["holds"], run_id, encode_hold(estimate_micro, state, fence)
    )
    await redis.incrby(found["held"], int(estimate_micro))
    now = int(datetime.now(timezone.utc).timestamp())
    await redis.zadd(found["exp"], {run_id: now + int(lease_seconds)})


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


async def rebuild_holds(db, redis) -> int:
    """Restore Redis holds from Postgres, then mark admissions ready."""
    try:
        rows = await db.fetch(
            """
            SELECT workspace_id, customer_id, run_id, estimate_micro, state, fence
            FROM reservations
            WHERE state IN ('reserved', 'executing', 'uncertain')
            """
        )
    except Exception as exc:
        await set_admissions_ready(redis, False)
        if "reservations" in str(exc) and "does not exist" in str(exc):
            log.error(
                "reservations table missing; apply migrations "
                "(backend/scripts/migrate.py) then restart"
            )
        raise
    count = 0
    totals: dict[tuple[str, str], int] = {}
    try:
        for row in rows:
            ws = str(row["workspace_id"])
            cust = str(row["customer_id"])
            found = keys_for(ws, cust, month_key())
            await redis.hset(
                found["holds"],
                str(row["run_id"]),
                encode_hold(
                    int(row["estimate_micro"]),
                    str(row["state"]),
                    int(row["fence"]),
                ),
            )
            now = int(datetime.now(timezone.utc).timestamp())
            await redis.zadd(
                found["exp"], {str(row["run_id"]): now + LEASE_SECONDS}
            )
            totals[(ws, cust)] = totals.get((ws, cust), 0) + int(row["estimate_micro"])
            count += 1
        for (ws, cust), total in totals.items():
            found = keys_for(ws, cust, month_key())
            await redis.set(found["held"], int(total))
        await set_admissions_ready(redis, True)
    except Exception:
        log.exception("rebuild_holds failed")
        await set_admissions_ready(redis, False)
        raise
    return count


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
