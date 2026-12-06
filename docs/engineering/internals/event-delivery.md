# Event delivery

The SDK never blocks an emit path on HTTP success. `emit_event_sync` writes the payload to a local SQLite outbox (`PRIMARY KEY (workspace_id, run_id)`), then drains with a short lease.

## Durability

- Enqueue uses `INSERT OR IGNORE` — duplicate run ids in the same workspace do not create a second row.
- Drain claims `pending → inflight`, posts without holding the SQLite lock, then deletes on success.
- Transient HTTP (`429`, `503`) requeues with backoff. Permanent codes (`400`, `401`, `403`, `404`, `409`, `422`) mark the row failed with a reason.
- Legacy outbox files that used `run_id` alone as the primary key are recreated in place to the composite key on connect.

## Backend

`POST /v1/ingest` commits `cost_events` + `ledger_facts` in one transaction. Settlement (Redis + receipt) runs after commit. `AGENTCOGS_FAULT=after_commit` is a test-only exit between those stages.
