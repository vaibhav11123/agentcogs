# Fault injection, reproduced — 18 December 2026

The claim in the README is falsifiable: kill Redis in the middle of an ingest, crash a budget hold
mid-flight, and the ledger still matches what the client sent, to the micro-USD.

This is that claim run four times, from a clean clone of `main` at `8ead02b`, on 18 December 2026.

## Result

| Run | Runs recorded | Client total | Drift | Recovery to zero drift | Total |
| --- | --- | --- | --- | --- | --- |
| 1 | 1,001 | 365,937 µUSD | **0 µUSD** | 0.74 s | 8.64 s |
| 2 | 1,001 | 365,937 µUSD | **0 µUSD** | 0.78 s | 8.34 s |
| 3 | 1,001 | 365,937 µUSD | **0 µUSD** | 0.80 s | 8.80 s |
| 4 | 1,001 | 365,937 µUSD | **0 µUSD** | 0.76 s | 8.59 s |

Every run: ledger = receipts = Redis spent = 365,937 micro-USD, 0 open holds. No drift in any run,
and the totals are identical across runs because the workload is deterministic.

The last line of the harness in every run: `ZERO DRIFT: ledger = receipts = redis spent = 365937
micro-USD, 1001 runs, 0 holds open`.

## The condition it holds under

- `FAULT_RUNS=1000`, `FAULT_WORKERS=8`, `FAULT_KILL_AFTER=300` — the defaults.
- The API is SIGKILLed (exit -9) while a budget hold is open.
- Redis is SIGKILLed (exit -9) with 6 ingest requests in flight.
- Admission returns 503 while holds rebuild, and the crashed hold settles afterwards (fence 1).
- One host, one Postgres, one Redis, localhost only. No Docker, no model provider, no network.

## What it does not cover

- A network partition, clock skew, or a Postgres failure. Only the Redis and API processes are killed.
- The client's own total is computed by the harness, so a bug in both the harness and the SDK would
  cancel out. The check is ledger against client, then receipts and the Redis counter against ledger.
- One machine, one day. Four runs is four runs, not a proof.

## Reproducing it from a clean checkout

Three things are needed beyond the README's one command, and each one bit us on a clean machine:

1. **The backend dependencies.** `scripts/fault_injection.sh` runs the API, which imports `orjson`,
   `resend`, `email-validator`, `python-jose` and `pydantic-settings`. They are declared in
   `backend/pyproject.toml`, which requires Python 3.12 or newer; on 3.10 the package install is
   refused, so they have to be installed directly:
   `pip install -e . fastapi uvicorn asyncpg redis pydantic pydantic-settings python-jose httpx orjson resend stripe email-validator`
2. **A Postgres with the pgcrypto extension.** `001_init.sql` runs `CREATE EXTENSION IF NOT EXISTS
   pgcrypto`, and `003_api_key_hash.sql` calls `digest(api_key, 'sha256')`. A server built without
   contrib (the bundled one used here) has neither. On any distribution Postgres this is
   `postgresql-contrib`; without it, a stub extension whose `digest(text,text)` maps onto the core
   `sha256()` is enough, and it produces the correct digest (`sha256('abc')` verified against the
   published value).
3. **`redis-server` on PATH.** The script checks for it and stops if it is missing; it does not
   install it.

With those three in place:

```bash
export PATH=/path/to/redis/src:$PATH
export ADMIN_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres
bash scripts/fault_injection.sh
```

Environment used: Python 3.10.12, PostgreSQL 16.2, Redis 7.2.5, Linux x86_64 container, no Docker.

## Verdict

No drift, in four consecutive runs, under the documented fault schedule. The claim as written holds.
