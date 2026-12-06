# What the budget check does

`agentcogs.run()` asks, before it enters the block, whether this customer is already over `monthly_budget_usd`. Enforcement stays off until the workspace turns it on. While it is off, an exceeded budget does not stop the block. The would-be block is recorded and the request continues. When the workspace turns enforcement on, an exceeded status raises `CustomerBudgetExceededError` and does not enter the block.

The local ledger is a different path. `agentcogs init` stores `budget_enforce` as false and records the sample. `agentcogs status` and `agentcogs export` show that flag. `agentcogs budget` prints a recommendation and leaves the flag false. Those commands do not raise `CustomerBudgetExceededError`.

`GET /v1/budget` is a read. It returns spent, holds, and the cap. It does not reserve.

`POST /v1/admissions` reserves under `run_id`. When `budget_enforce` is true, `busy` and `exceeded` reject (or busy retries within a bound in the SDK). When enforcement is off, those decisions are audited and the run may continue. An estimate is not an upper bound unless the caller supplied one. After a Redis restart, enforcing admission waits until holds are rebuilt from the `reservations` table; until then the system is best-effort bounded admission, not a hard spending cap.

- Two calls that only use the pre-check can both pass. Both can spend. The admissions route reserves so concurrent estimates past the cap cannot both return `ok`.
- A LiteLLM callback records `response_cost` after the provider has answered, so it cannot stop that call. LiteLLM does not ship the callback. You copy it from this repository.
- Ingest does not block the model call. A failed post sits in the local outbox and is retried.
- The check does not include people, infrastructure, or the rest of the bill. It compares attributed AI cost already stored for this customer with the budget you set.

`spent_usd`, `budget_usd`, `remaining_usd`, and `hold_usd` are dollar amounts written to six decimal places, one micro-USD. With no cap, `remaining_usd` is null. The comparison that sets `ok`, `warn`, or `exceeded` uses those decimals.

If Redis cannot be read, spent is the sum of settlement receipts for the month plus committed runs that do not have a receipt yet. A run that reached the database and died before settlement still counts.

The margin on the customer page is a different number. It is the fee minus attributed AI cost. See [cost-methodology.md](cost-methodology.md).
