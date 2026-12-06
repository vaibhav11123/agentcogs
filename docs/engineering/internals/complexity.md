# Complexity

Hot paths:

| Path | Cost |
| --- | --- |
| Redis `reserve` / `settle` | O(1) Lua on one hash tag `{ws:…:cust:…}` |
| Ingest commit | O(calls) inserts inside one transaction |
| Outbox drain | O(claimed rows); HTTP outside the SQLite lock |
| Reconcile | O(distinct customers with facts) + chunked receipt inserts |

Pool max defaults to 20. At high concurrency, ingest throughput plateaus on pool wait and the outbox lock around claim — measured in `docs/accounting-bench.md`.
