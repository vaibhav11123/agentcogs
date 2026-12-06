# Ledger

Postgres is the source of truth for incurred cost.

| Table | Role |
| --- | --- |
| `cost_events` | Wire event; unique on `(workspace_id, id)` where `id` is `run_id` |
| `ledger_facts` | Incurred micro-USD per run; unique on `(workspace_id, run_id)` |
| `allocation_lines` | Per-call micro when priced from the book |
| `settlement_receipts` | Proof Redis was (or should be) charged for that fact |

A second delivery with the same bill is a duplicate (`200` + `duplicate`). A different bill for the same run id is `409`. Cross-tenant replay keeps the owner already stored on the fact.
