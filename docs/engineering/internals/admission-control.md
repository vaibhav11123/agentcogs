# Admission control

Run-scoped reservations live in Postgres (`reservations`) and Redis holds.

## Decision path

`POST /v1/admissions` loads the customer budget, checks `admissions:ready`, then runs `reserve_full` (Lua in `backend/app/kernel/admit.lua`). Decisions: `ok`, `warn`, `busy`, `exceeded`. An accepted hold stores `estimate:state:fence` in the holds hash and bumps `held`.

Renew / release / uncertain are fence-checked. Ingest settles the hold via `settle` Lua and writes `settlement_receipts`.

## Rebuild

On Redis loss, `rebuild_holds` reloads reserved rows from Postgres and sets `admissions:ready=1`. Enforce mode returns 503 while rebuilding.

## Quiescence

After writers stop, Redis `spent` for `(workspace, customer, month)` equals `SUM(settlement_receipts.actual_micro)`. Reconcile inserts missing receipts from `ledger_facts` and CAS-repairs spent when Redis is behind.
