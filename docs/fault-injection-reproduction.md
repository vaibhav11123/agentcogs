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

---

# Postgres killed mid-ingest — 18 December 2026

`python3 bench/pg_kill.py`. The script owns the database: `initdb` into a temp
directory, its own port and socket directory, migrations applied from
`backend/migrations/versions`, the API started against it, the postmaster
**SIGKILLed** at ~300 accepted runs with 8 requests in flight, held down for five
seconds, restarted, and the ledger compared with what the client sent.

Nothing attaches to a server it cannot restart. That was the reason the first
attempt was unmeasurable: a SIGKILLed postmaster leaves its backends holding the
socket and `pg_ctl` refuses to start against the pid still named in
`postmaster.pid`. The script now waits for the pid to leave the process table
(a zombie still answers `kill -0`), clears the pid and socket files, and starts
again.

| Client retry budget | Accepted | Lost | Ledger | Client total | Drift | Receipts = ledger |
| --- | --- | --- | --- | --- | --- | --- |
| 8 attempts (~1.8 s) | 984 | **16** | 360,771 µUSD | 365,937 µUSD | **−5,166** | yes |
| 30 attempts (~10 s) | 1,000 | 0 | 365,937 µUSD | 365,937 µUSD | **0** | yes |

Recovery timings, same in both runs: postmaster gone 0.05 s after the kill,
Postgres answering 5.16 s after the kill (the five-second outage plus crash
recovery), load finished 11–12 s.

**What this says.** With a five-second Postgres outage, the API keeps what it
accepted and its books stay internally consistent: receipts equal the ledger in
both runs, and no hold leaks or settles twice. The 16 missing runs in the first
row are the *client* giving up after 1.8 seconds, not the server losing anything:
with a retry budget long enough to outlast the outage, the ledger matches the
client to the micro-USD. The client-side answer to that window is the SDK's
on-disk outbox, which writes before delivery; a bare HTTP client with a short
retry budget will lose what it stops retrying.
