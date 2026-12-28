# Hold rebuild publication fence

## Reproduced fault

The prior implementation at `317938c1580f8f40243ec681922b57715c0f96c8` reads active
reservations from Postgres and writes the Redis hold hash and aggregate after that read.
It does not invalidate an in-flight rebuild when another process settles a reservation.
The regression gates actual SQL snapshot delivery and schedules a second worker to
close a 4,000 micro-USD hold, while a separate 7,000 micro-USD hold stays active.
The closed run belongs to the preceding month; the hold aggregate spans months.

On the old code, both the independent-connection and separate-process variants fail
at the assertion that the settled hold must not reappear. The expected held total
is 7,000 micro-USD and expected spent total for the closed run is 1,234 micro-USD.

## Repair

- Hold generation is keyed by **workspace and customer**, matching the existing
  hold hash, expiry index and counter. Spent remains month-scoped.
- All reserve, settle, clear, write and expiry-sweep mutations replace the same
  opaque generation inside the corresponding Redis Lua operation. The standalone
  clear/write paths are now atomic. A no-hold settlement still invalidates a rebuild.
- Rebuild captures the token before reading that customer's SQL snapshot, then uses
  one atomic Lua compare-and-publish. A rejected snapshot is explicitly logged and
  retried from Postgres, at most four attempts. Retry exhaustion fails closed.
- A reset or recreation of the version key does not reuse an integer revision.
  Existing live-cache holds are preserved because reserve can reach Redis before its
  durable reservation row. A settled marker vetoes restoration. The held counter
  is recomputed using exact Redis integer increments and the resulting hold hash.

## Evidence and reproduction

Run with disposable Postgres and Redis instances, never a production database
(the existing test helper wipes the public schema):

```bash
export DATABASE_URL='<isolated local Postgres URL>'
export REDIS_URL='<isolated local Redis URL>'
PYTHONPATH=backend:src pytest -q backend/tests/test_hold_rebuild_fencing.py
PYTHONPATH=backend:src pytest -q backend/tests/
```

Observed December 29, 2026: Python 3.12, PostgreSQL 17.12, Redis 8.0.2,
real SQL and real Redis Lua; no mock database/cache. The old code failed both
synchronized race variants (2/2); candidate backend suite passed **130/130**,
and the separate SDK suite passed **101/101**. The backend includes five new cases: two independent connections, two separate OS processes,
separate processes with simulated customer cache-key loss, all hold mutators sharing
the cross-month generation, and preservation of a cache-first reservation awaiting
its SQL row.

Each race asserts the schedule actually occurred, the stale publication was rejected,
exact active reservation membership and held counter, no settled hold or expiry entry,
and the independently chosen 1,234 micro-USD value against ledger facts, unique
settlement receipt and Redis spent, including duplicate settlement replay. The
separate-process worker invokes the actual service path, not a synthetic rewrite of it;
it is not a two-HTTP-server load benchmark.

## Limits

This proves the specific stale-rebuild interleaving and tested controls, not that
every cross-store crash or all multi-replica settlement schedules are solved.
The cache token is not a durable Postgres claim, a transaction across stores, or a
global Redis readiness epoch. A missing generation invalidates an old attempt; the
cache-key loss test does not claim a full Redis process restart or lost-response test.
The existing unique fact and receipt keys are unchanged. Mixed-version deployment
is unsafe for the new protocol because old mutators do not advance the generation;
do not roll this into a live mixed-version cluster without a coordinated upgrade
and separate end-to-end fault validation.
