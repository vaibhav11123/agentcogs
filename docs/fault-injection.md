# Fault injection: Redis dies mid-ingest, a hold crashes mid-flight

```bash
bash scripts/fault_injection.sh
```

One command. It creates a disposable database on the local Postgres, applies the
migrations, starts a private Redis and the API, breaks both on purpose, and drops
the database on exit. No Docker, no model provider, about five seconds.

Postgres must accept `postgresql://postgres:postgres@127.0.0.1:5432/postgres`
(or set `ADMIN_DATABASE_URL` / `DATABASE_URL_BASE`), `psql` and `redis-server`
must be on `PATH`, and the backend dependencies must be installed
(`pip install -e ".[dev]" && pip install -e ./backend`).

## What it proves

The ledger is the record. Redis is a cache of it. The harness breaks the running
stack in the two places money is most likely to go missing:

1. A budget hold is reserved for a run, and the API is killed with `SIGKILL`
   before that run settles. Until the API restarts, the hold exists only in the
   `reservations` table.
2. Ingestion is running when Redis is killed with `SIGKILL`. Requests keep
   committing to Postgres while settlement fails, so the ledger moves and the
   cache does not. Redis is then restarted empty: the spent counter is gone.

Then it restarts the API twice, settles the crashed run with the fence from its
admission, and checks that the ledger, the settlement receipts, and the rebuilt
Redis counter agree with the client's own total.

## The run

1001 unique runs, one customer, budget enforcement on, 8 concurrent posters.
The writers pause for the one reading taken just before the kill, so that row is
not a mix of two moments.
Measured on Linux: python 3.12.16, PostgreSQL 16.2, Redis 6.2.14.

```text
checkpoint                    runs  ledger  receipts  redis   held   holds  reserved  ready
----------------------------  ----  ------  --------  ------  -----  -----  --------  -----
start                         0     0       0         0       0      0      0         yes
api killed with hold open     0     0       0         0       60000  1      1         yes
api restarted, hold rebuilt   0     0       0         0       60000  1      1         yes
before redis kill             313   101307  101307    101307  60000  1      1         yes
load finished, redis dead     1000  323937  101970    down    down   down   1         no
redis restarted empty         1000  323937  101970    0       0      0      1         no
api restarted, holds rebuilt  1000  323937  323937    323937  60000  1      1         yes
converged                     1001  365937  365937    365937  0      0      0         yes
```

`runs` is rows in `ledger_facts`, `ledger` is their micro-USD sum, `receipts` is
`settlement_receipts`, `redis` is the rebuilt spent counter, `held` is the sum of
open holds, and `reserved` counts reservations still `reserved`, `executing`, or
`uncertain`. Money columns are micro-USD. `down` means Redis was not reachable at
that checkpoint.

Reading down the table:

- The hold is 60,000 micro-USD, reserved, then still there after the API is
  killed and rebuilt from Postgres. The ledger is empty: nothing settled yet.
- At the Redis kill, 313 runs had been accepted and 5 posts were in flight.
  Redis held exactly the ledger total at that moment. The count at the kill moves
  by a few runs between machines; the converged row does not.
- Redis dies. The load finishes anyway: 1000 ledger rows, 323,937 micro-USD. The
  receipts stop at 101,970 because settlement is what failed.
- Redis comes back empty. Admission refuses new holds with
  `503 ADMISSION_REBUILDING` instead of guessing a spend.
- The API restarts: the hold is rebuilt (60,000), reconcile writes the missing
  receipts and sets the counter from them, and admission answers again.
- The crashed run settles with its fence. Final: 1001 runs, and the ledger, the
  receipts, and the Redis counter are all 365,937 micro-USD. Zero drift.

The harness exits non-zero unless the table ends in agreement **and** both faults
landed: Redis killed by a signal with at least one ingest in flight, the API
killed by a signal with a hold open, admission refusing during the rebuild, and
the hold settling afterwards.

## How the checks work

`bench/drift.py` holds the arithmetic and nothing else, so its own tests can feed
it counters that disagree in one way at a time (`tests/test_fault_injection_check.py`):
a lost run, a run charged twice, missing receipts, a Redis counter ahead of or
behind the ledger, an open hold, a reservation without an outcome, an unreadied
cache.

`bench/fault_injection.py` drives the stack: it seeds a workspace with
enforcement on, reserves the hold, kills and restarts the API, posts runs while
killing Redis, restarts both, and settles the crashed run. `FAULT_RUNS`,
`FAULT_WORKERS`, `FAULT_KILL_AFTER`, and `FAULT_CONVERGE_SECONDS` shrink or
stretch it. The API log is kept when `FAULT_LOG_DIR` is set.

The live admission tests cover the same crash-then-rebuild path in
`backend/tests/test_admission_lifecycle.py`, against real Postgres and Redis.

## What this does not prove

It is not a proof of exactly-once delivery or linearizability, and it does not
crash Postgres: the database is the source of truth here, so its own durability
is assumed. It also does not cover a client that never retries; that case is the
reconcile sweep in [accounting-bench.md](accounting-bench.md).
