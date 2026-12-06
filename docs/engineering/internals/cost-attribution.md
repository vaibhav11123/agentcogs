# Cost attribution

Pricing uses the published book (`fixture-v1` in tests). Lanes (`uncached_input`, cache writes, output, …) map tokens to micro-USD with half-up integer math — no floats in the ledger.

When `calls` are present on ingest, `allocate_case` fills `allocation_lines` and the sum becomes `incurred_micro`. When only `total_usd` is present, that wire total is stored as micro after `usd_to_micro`.

Shared-cache splits must sum to the priced total (`split_equal`). Month keys are UTC calendar months; a February replay of a January run does not move January spent.
