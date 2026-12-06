# AgentCOGS walkthrough

## Index

**Claims**

- INV-01 One fingerprint is one charge. Assumption: same workspace.
- INV-02 Same run id in two workspaces is two facts.
- INV-03 Allocations for a priced run sum to incurred.
- INV-04 Replay settles the stored month.
- INV-05 After quiescence Redis spent matches receipts.
- INV-06 Settle and release are fenced and once.
- INV-07 Redis restart rebuilds holds before enforcing admit.
- INV-08 A timeout is indeterminate until an authoritative read.
- INV-09 Unknown usage is never stored as zero dollars.
- INV-10 Anthropic inclusive input is uncached + cache read + cache write.

**Refusals:** not linearizable · not exactly-once · not a GPU-energy bill · not a hard cap unless the estimate is an upper bound and holds survived Redis loss.

**Counterexamples**

- Shared `preflight` hold → `backend/tests/test_admission_lifecycle.py`
- Global run id → `backend/tests/test_workspace_run_id.py`
- Replay moved the month → `backend/tests/test_month_replay.py`
- Event only after failed POST → `tests/test_outbox_durability.py`
- Reconcile interleaving → `backend/tests/test_reconcile.py`

**Functions**

1. `src/agentcogs/budget.py` `run` · `tests/test_budget.py`
2. `src/agentcogs/provider_watch.py` `priced_calls` · `tests/test_usage_normalization.py`
3. `src/agentcogs/outbox.py` `enqueue`/`drain` · `tests/test_outbox_durability.py`
4. `backend/app/routes/ingest.py` `ingest` · `backend/tests/test_ingest_calls.py`
5. `backend/app/kernel/admit.lua` via `POST /v1/admissions` · `backend/tests/test_admission_lifecycle.py`
6. `backend/app/jobs/reconcile.py` `reconcile` · `backend/tests/test_reconcile.py`
7. `docs/accounting-bench.md` measured numbers

## Hostile questions

- "A timeout returned. Did the customer pay?" Indeterminate until the fact is read. `test_inv08_crash_after_commit_before_settle`.
- "Redis restarted. Can I admit another $40?" Not while enforcement is on and `admissions:ready` is unset. `test_inv07_redis_restart_rebuilds_holds`.
- "Same run id, two workspaces." Two facts. `test_inv02_two_workspaces_one_run_id`.
- "I replayed in February." January's key still holds January micros. `test_inv04_february_replay_keeps_january`.
- "You counted the cache twice." Anthropic `500+2000+1500` is inclusive `4000`. `tests/test_usage_normalization.py`.
- "Is the book the invoice?" No. Provenance says which. `tests/test_provenance.py`.
- "Is this linearizable? Exactly once?" No, and no.
- "What wakes you up?" A dead letter, an outbox row past the retry cap, or Redis spent that still disagrees after writers stop.

## Story

A customer makes a model call. How does that response become one attributed, durable cost when the process dies or the request is delivered twice?

See [ARCHITECTURE.md](ARCHITECTURE.md), [docs/cost-methodology.md](docs/cost-methodology.md), [docs/budget-semantics.md](docs/budget-semantics.md), [docs/accounting-bench.md](docs/accounting-bench.md).
