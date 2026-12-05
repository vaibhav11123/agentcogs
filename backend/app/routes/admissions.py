"""POST /v1/admissions — reserve, renew, release, mark uncertain."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

import redis as redis_lib
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..deps import auth_workspace_by_api_key
from ..services import admission as adm
from ..services.admission import (
    LEASE_SECONDS,
    MAX_LIFE_SECONDS,
    admissions_ready,
    clear_hold,
    get_reservation,
    month_date,
    reserve_full,
    sum_holds,
    upsert_reservation,
    write_hold,
)

router = APIRouter()
log = logging.getLogger("agentcogs.admissions")


class AdmitBody(BaseModel):
    customer: str = Field(..., min_length=1, max_length=128)
    run_id: str
    estimate_micro: int
    adjust: bool = False

    def run_uuid(self) -> uuid.UUID:
        try:
            return uuid.UUID(self.run_id)
        except ValueError as exc:
            raise HTTPException(422, detail="run_id must be a UUID") from exc


class FenceBody(BaseModel):
    fence: int
    estimate_micro: Optional[int] = None
    adjust: bool = False
    phase: Optional[str] = None


def _detail(code: str, status: int = 422):
    raise HTTPException(status, detail=code)


async def _customer(db, ws_id, external_id: str):
    row = await db.fetchrow(
        "SELECT id, monthly_budget_usd FROM customers "
        "WHERE workspace_id=$1 AND external_id=$2",
        ws_id,
        external_id,
    )
    if not row:
        raise HTTPException(404, detail="CUSTOMER_NOT_FOUND")
    return row


async def _enforce(db, ws_id) -> bool:
    try:
        flag = await db.fetchval(
            "SELECT budget_enforce FROM workspaces WHERE id = $1", ws_id
        )
    except Exception:
        return False
    return flag if isinstance(flag, bool) else False


def _budget_micro(row) -> int | None:
    raw = row["monthly_budget_usd"]
    if raw is None:
        return None
    return int(round(float(raw) * 1_000_000))


async def _maybe_age_to_uncertain(db, redis, row: dict) -> dict:
    created = row["created_at"]
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - created).total_seconds()
    if age >= MAX_LIFE_SECONDS and row["state"] in {"reserved", "executing"}:
        await db.execute(
            """
            UPDATE reservations SET state = 'uncertain'
            WHERE workspace_id = $1 AND run_id = $2
            """,
            row["workspace_id"],
            row["run_id"],
        )
        row = dict(row)
        row["state"] = "uncertain"
        await write_hold(
            redis,
            str(row["workspace_id"]),
            str(row["customer_id"]),
            str(row["run_id"]),
            int(row["estimate_micro"]),
            "uncertain",
            int(row["fence"]),
        )
    return row


def _body(
    *,
    decision: str,
    run_id: str,
    fence: int,
    state: str,
    estimate_micro: int,
    spent_micro: int,
    held_micro: int,
    budget_micro: int | None,
    enforce: bool,
    noop: bool = False,
) -> dict[str, Any]:
    out = {
        "decision": decision,
        "run_id": run_id,
        "fence": fence,
        "state": state,
        "estimate_micro": estimate_micro,
        "spent_micro": spent_micro,
        "held_micro": held_micro,
        "budget_micro": budget_micro,
        "enforce": enforce,
    }
    if noop:
        out["noop"] = True
    return out


@router.post("/v1/admissions")
async def create_admission(
    body: AdmitBody,
    request: Request,
    ws: dict = Depends(auth_workspace_by_api_key),
):
    db = request.app.state.db
    redis = request.app.state.redis
    ws_id = ws["id"]
    run_uuid = body.run_uuid()

    if body.estimate_micro is None:
        _detail("ESTIMATE_REQUIRED")
    if not isinstance(body.estimate_micro, int):
        _detail("ESTIMATE_REQUIRED")
    if body.estimate_micro < 0:
        _detail("ESTIMATE_NEGATIVE")

    cust = await _customer(db, ws_id, body.customer)
    cust_id = cust["id"]
    budget_micro = _budget_micro(cust)
    enforce = await _enforce(db, ws_id)

    existing = await get_reservation(db, ws_id, run_uuid)
    if existing:
        existing = await _maybe_age_to_uncertain(db, redis, existing)
        if existing["state"] == "settled":
            spent = int(await adm.spent_micro(redis, str(ws_id), str(cust_id)))
            held = await sum_holds(redis, str(ws_id), str(cust_id))
            return _body(
                decision="ok",
                run_id=str(run_uuid),
                fence=int(existing["fence"]),
                state="settled",
                estimate_micro=int(existing["estimate_micro"]),
                spent_micro=spent,
                held_micro=held,
                budget_micro=budget_micro,
                enforce=enforce,
            )
        if existing["state"] == "released":
            # allow new lifecycle after release by falling through? Plan: same id after
            # expiry resolves existing lifecycle. Released means prior outcome returned.
            spent = int(await adm.spent_micro(redis, str(ws_id), str(cust_id)))
            held = await sum_holds(redis, str(ws_id), str(cust_id))
            return _body(
                decision="ok",
                run_id=str(run_uuid),
                fence=int(existing["fence"]),
                state="released",
                estimate_micro=int(existing["estimate_micro"]),
                spent_micro=spent,
                held_micro=held,
                budget_micro=budget_micro,
                enforce=enforce,
            )
        if int(existing["estimate_micro"]) != int(body.estimate_micro) and not body.adjust:
            raise HTTPException(409, detail="ESTIMATE_CONFLICT")
        # same estimate or adjust: renew-style idempotent
        if int(existing["estimate_micro"]) == int(body.estimate_micro) and not body.adjust:
            spent = int(await adm.spent_micro(redis, str(ws_id), str(cust_id)))
            held = await sum_holds(redis, str(ws_id), str(cust_id))
            return _body(
                decision="ok",
                run_id=str(run_uuid),
                fence=int(existing["fence"]),
                state=str(existing["state"]),
                estimate_micro=int(existing["estimate_micro"]),
                spent_micro=spent,
                held_micro=held,
                budget_micro=budget_micro,
                enforce=enforce,
            )

    if enforce:
        try:
            ready = await admissions_ready(redis)
        except (redis_lib.exceptions.RedisError, OSError):
            raise HTTPException(503, detail="ADMISSION_UNAVAILABLE") from None
        if not ready:
            raise HTTPException(503, detail="ADMISSION_REBUILDING")

    try:
        decision, spent_micro, held_micro = await reserve_full(
            redis,
            str(ws_id),
            str(cust_id),
            str(run_uuid),
            int(body.estimate_micro),
            LEASE_SECONDS,
            budget_micro,
        )
    except (redis_lib.exceptions.RedisError, OSError):
        if enforce:
            raise HTTPException(503, detail="ADMISSION_UNAVAILABLE") from None
        await db.execute(
            """
            INSERT INTO budget_audit
              (workspace_id, customer_id, legacy_status, reserve_decision,
               spent_micro, held_micro, estimate_micro, budget_micro)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
            """,
            ws_id,
            cust_id,
            "admission_unavailable",
            "ok",
            0,
            0,
            int(body.estimate_micro),
            budget_micro,
        )
        return _body(
            decision="ok",
            run_id=str(run_uuid),
            fence=0,
            state="reserved",
            estimate_micro=int(body.estimate_micro),
            spent_micro=0,
            held_micro=0,
            budget_micro=budget_micro,
            enforce=enforce,
        )

    if decision in {"busy", "exceeded"}:
        return _body(
            decision=decision,
            run_id=str(run_uuid),
            fence=0,
            state="reserved",
            estimate_micro=int(body.estimate_micro),
            spent_micro=spent_micro,
            held_micro=held_micro,
            budget_micro=budget_micro,
            enforce=enforce,
        )

    fence = 1
    state = "reserved"
    if existing and body.adjust:
        fence = int(existing["fence"]) + 1
        state = str(existing["state"]) if existing["state"] in {"reserved", "executing"} else "reserved"
        await write_hold(
            redis,
            str(ws_id),
            str(cust_id),
            str(run_uuid),
            int(body.estimate_micro),
            state,
            fence,
        )
        # re-read held after adjust
        held_micro = await sum_holds(redis, str(ws_id), str(cust_id))

    await upsert_reservation(
        db,
        workspace_id=ws_id,
        run_id=run_uuid,
        customer_id=cust_id,
        estimate_micro=int(body.estimate_micro),
        state=state,
        fence=fence,
        month=month_date(),
    )

    status_code = 201 if not existing else 200
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=status_code,
        content=_body(
            decision=decision,
            run_id=str(run_uuid),
            fence=fence,
            state=state,
            estimate_micro=int(body.estimate_micro),
            spent_micro=spent_micro,
            held_micro=held_micro,
            budget_micro=budget_micro,
            enforce=enforce,
        ),
    )


@router.post("/v1/admissions/{run_id}/renew")
async def renew_admission(
    run_id: str,
    body: FenceBody,
    request: Request,
    ws: dict = Depends(auth_workspace_by_api_key),
):
    db = request.app.state.db
    redis = request.app.state.redis
    ws_id = ws["id"]
    try:
        run_uuid = uuid.UUID(run_id)
    except ValueError as exc:
        raise HTTPException(422, detail="run_id must be a UUID") from exc

    row = await get_reservation(db, ws_id, run_uuid)
    if not row:
        raise HTTPException(404, detail="CUSTOMER_NOT_FOUND")
    if row["state"] in {"settled", "released"}:
        spent = int(await adm.spent_micro(redis, str(ws_id), str(row["customer_id"])))
        held = await sum_holds(redis, str(ws_id), str(row["customer_id"]))
        return _body(
            decision="ok",
            run_id=str(run_uuid),
            fence=int(row["fence"]),
            state=str(row["state"]),
            estimate_micro=int(row["estimate_micro"]),
            spent_micro=spent,
            held_micro=held,
            budget_micro=None,
            enforce=await _enforce(db, ws_id),
        )
    if int(body.fence) != int(row["fence"]):
        raise HTTPException(409, detail="STALE_FENCE")

    estimate = (
        int(body.estimate_micro)
        if body.estimate_micro is not None
        else int(row["estimate_micro"])
    )
    if estimate != int(row["estimate_micro"]) and not body.adjust:
        raise HTTPException(409, detail="ESTIMATE_CONFLICT")

    new_fence = int(row["fence"]) + 1
    state = str(row["state"])
    if body.phase == "executing":
        state = "executing"

    await db.fetchrow(
        """
        UPDATE reservations
        SET fence = $3, estimate_micro = $4, state = $5,
            lease_until = NOW() + interval '300 seconds'
        WHERE workspace_id = $1 AND run_id = $2
        RETURNING *
        """,
        ws_id,
        run_uuid,
        new_fence,
        estimate,
        state,
    )
    await write_hold(
        redis,
        str(ws_id),
        str(row["customer_id"]),
        str(run_uuid),
        estimate,
        state,
        new_fence,
    )
    spent = int(await adm.spent_micro(redis, str(ws_id), str(row["customer_id"])))
    held = await sum_holds(redis, str(ws_id), str(row["customer_id"]))
    enforce = await _enforce(db, ws_id)
    return _body(
        decision="ok",
        run_id=str(run_uuid),
        fence=new_fence,
        state=state,
        estimate_micro=estimate,
        spent_micro=spent,
        held_micro=held,
        budget_micro=None,
        enforce=enforce,
    )


@router.post("/v1/admissions/{run_id}/release")
async def release_admission(
    run_id: str,
    body: FenceBody,
    request: Request,
    ws: dict = Depends(auth_workspace_by_api_key),
):
    db = request.app.state.db
    redis = request.app.state.redis
    ws_id = ws["id"]
    try:
        run_uuid = uuid.UUID(run_id)
    except ValueError as exc:
        raise HTTPException(422, detail="run_id must be a UUID") from exc

    row = await get_reservation(db, ws_id, run_uuid)
    if not row:
        return _body(
            decision="ok",
            run_id=str(run_uuid),
            fence=0,
            state="released",
            estimate_micro=0,
            spent_micro=0,
            held_micro=0,
            budget_micro=None,
            enforce=await _enforce(db, ws_id),
            noop=True,
        )
    if row["state"] in {"released", "settled"}:
        spent = int(await adm.spent_micro(redis, str(ws_id), str(row["customer_id"])))
        return _body(
            decision="ok",
            run_id=str(run_uuid),
            fence=int(row["fence"]),
            state=str(row["state"]),
            estimate_micro=int(row["estimate_micro"]),
            spent_micro=spent,
            held_micro=await sum_holds(redis, str(ws_id), str(row["customer_id"])),
            budget_micro=None,
            enforce=await _enforce(db, ws_id),
        )
    if int(body.fence) != int(row["fence"]):
        raise HTTPException(409, detail="STALE_FENCE")

    await db.execute(
        """
        UPDATE reservations SET state = 'released'
        WHERE workspace_id = $1 AND run_id = $2
        """,
        ws_id,
        run_uuid,
    )
    await clear_hold(redis, str(ws_id), str(row["customer_id"]), str(run_uuid))
    spent = int(await adm.spent_micro(redis, str(ws_id), str(row["customer_id"])))
    return _body(
        decision="ok",
        run_id=str(run_uuid),
        fence=int(row["fence"]),
        state="released",
        estimate_micro=int(row["estimate_micro"]),
        spent_micro=spent,
        held_micro=await sum_holds(redis, str(ws_id), str(row["customer_id"])),
        budget_micro=None,
        enforce=await _enforce(db, ws_id),
    )


@router.post("/v1/admissions/{run_id}/uncertain")
async def mark_uncertain(
    run_id: str,
    body: FenceBody,
    request: Request,
    ws: dict = Depends(auth_workspace_by_api_key),
):
    db = request.app.state.db
    redis = request.app.state.redis
    ws_id = ws["id"]
    try:
        run_uuid = uuid.UUID(run_id)
    except ValueError as exc:
        raise HTTPException(422, detail="run_id must be a UUID") from exc

    row = await get_reservation(db, ws_id, run_uuid)
    if not row:
        raise HTTPException(404, detail="CUSTOMER_NOT_FOUND")
    if int(body.fence) != int(row["fence"]):
        raise HTTPException(409, detail="STALE_FENCE")

    await db.execute(
        """
        UPDATE reservations SET state = 'uncertain'
        WHERE workspace_id = $1 AND run_id = $2
        """,
        ws_id,
        run_uuid,
    )
    await write_hold(
        redis,
        str(ws_id),
        str(row["customer_id"]),
        str(run_uuid),
        int(row["estimate_micro"]),
        "uncertain",
        int(row["fence"]),
    )
    spent = int(await adm.spent_micro(redis, str(ws_id), str(row["customer_id"])))
    return _body(
        decision="ok",
        run_id=str(run_uuid),
        fence=int(row["fence"]),
        state="uncertain",
        estimate_micro=int(row["estimate_micro"]),
        spent_micro=spent,
        held_micro=await sum_holds(redis, str(ws_id), str(row["customer_id"])),
        budget_micro=None,
        enforce=await _enforce(db, ws_id),
    )
