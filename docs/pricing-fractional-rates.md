# Fractional price-book rates — 18 December 2026

`price_call` read the rate with `int(book["usd_per_million"][...])`. Any rate with
cents under a dollar per million was truncated before it was multiplied, and a
rate below one dollar per million became **zero**, so every call on that model
priced at nothing.

## What it cost, on real published prices

| Model (list price, USD per million) | Before | After |
| --- | --- | --- |
| GPT-4o-mini, input 0.15 / output 0.60 | **0.00** — both lanes truncate to 0 | correct |
| GPT-4o-mini, 10M input + 1M output (true $2.10) | **$0.00 billed** | $2.10 |
| GPT-4o, input 2.50 | 20% under-billed (2.50 → 2) | correct |
| Gemini 1.5 Flash, input 0.075 | **0.00** | correct |
| Claude 3.5 Sonnet, 3.00 / 15.00 | correct (integers) | unchanged |

Any model priced below one dollar per million billed nothing at all; any model
with cents billed a truncated rate. The packaged fixture book uses integers, so
nothing in the test suite showed it.

## The fix

- `kernel/money.py` gains `rate_fraction(value)` → exact `(numerator, denominator)`
  via `Decimal.as_integer_ratio()`. A float is read through its shortest `repr`,
  so `0.15` is `3/20`, not the binary approximation. A string (`"0.15"`) and a
  `Decimal` are read exactly.
- `lane_micro_fraction(tokens, rate_num, rate_den, num, den)` does the whole
  calculation in integers and rounds half up once, at the end. No float touches
  the money path.
- `price_call` uses both. `lane_micro` keeps its signature and now delegates, so
  an integer rate produces a bit-identical result.

## What does not change

- **No stored total moves.** Every price book in the repository is integer-only,
  so the arithmetic is identical: `lane_micro(1000, 3, 1, 1)` is 3,000 before and
  after. There is no migration for the ledger, the receipts or the reservations.
- **The book format only widens.** `usd_per_million` accepts an int, a string or a
  number; a string is the safest for exactness. No key is renamed or removed.
- **The API surface and the ledger semantics are untouched.**
- **The CI baseline still holds, and it was re-derived rather than assumed:**
  `python scripts/cost_gate.py` prints 323,937 micro-USD over 1,000 runs, exactly
  the committed baseline, after the fix.

## Tests

`backend/tests/test_pricing_fractional_rates.py` and
`backend/tests/test_money_rates.py`. On main, before the fix: 5 failed, the first
on `assert 0 == 150` — 1,000 tokens at $0.15 per million billed zero instead of
150 micro-USD. After: 11 passed. Full backend suite: 85 passed, 9 skipped.

The CI cost gate cannot catch this class on its own, because it prices the
integer fixture book; the unit tests are what hold it.
