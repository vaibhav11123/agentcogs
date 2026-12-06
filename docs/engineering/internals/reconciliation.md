# Reconciliation

`app.jobs.reconcile.reconcile` runs inside the API process.

1. Sweep expired Redis holds.
2. Insert `settlement_receipts` for any `ledger_facts` row that lacks one.
3. For each `(workspace, customer, month)`, sum receipts and CAS-set Redis `spent` when the cache is behind or empty. A settle that lands after the sum is not overwritten with a smaller value (CAS checks current == expected_old and new >= current semantics in `_CAS_SET`).

Recovery after `AGENTCOGS_FAULT=after_commit` or a Redis restart is this loop plus client replay of the same run ids. The ledger does not move on replay.
