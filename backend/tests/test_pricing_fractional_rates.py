"""A fractional book rate must not be truncated to an integer.

``price_call`` used to read the rate with ``int(book["usd_per_million"][...])``,
so a rate of 0.15 USD per million - a real GPT-4o-mini input price - billed
nothing at all, and 2.5 billed as 2. For a product whose purpose is attributing
cost per customer, billing zero is the worst failure available.

Measured on main before the fix: 1,000 tokens at 0.15 priced to 0 micro-USD and
1,000 tokens at 2.5 priced to 2,000. After: 150 and 2,500.
"""

from __future__ import annotations

from agentcogs.kernel.attribute import price_call
from agentcogs.localstore import price_book


def book(rate, output=15):
    return {
        "usd_per_million": {"input": rate, "output": output},
        "lanes": {
            "uncached_input": {"base": "input", "num": 1, "den": 1},
            "cache_read": {"base": "input", "num": 1, "den": 10},
            "cache_write_5m": {"base": "input", "num": 5, "den": 4},
            "output": {"base": "output", "num": 1, "den": 1},
        },
        "reasoning_lane": "reasoning",
    }


def test_fractional_rate_below_one_dollar_is_not_zero():
    # 1,000 tokens x $0.15 per million = $0.00015 = 150 micro-USD.
    _priced, total = price_call({"uncached_input": 1000}, book(0.15))
    assert total == 150


def test_fractional_rate_above_one_dollar_is_not_truncated():
    # 1,000 tokens x $2.50 per million = $0.0025 = 2,500 micro-USD.
    _priced, total = price_call({"uncached_input": 1000}, book(2.5))
    assert total == 2500


def test_integer_rate_is_unchanged():
    _priced, total = price_call({"uncached_input": 1000}, book(3))
    assert total == 3000


def test_lane_factor_applies_to_a_fractional_rate():
    # cache_read is one tenth of input: 1,000 tokens x $0.15/M / 10 = 15 micro-USD.
    _priced, total = price_call({"cache_read": 1000}, book(0.15))
    assert total == 15


def test_output_lane_uses_its_own_rate():
    _priced, total = price_call({"output": 1000}, book(0.15, output=0.6))
    assert total == 600


def test_string_and_float_rates_agree():
    assert price_call({"uncached_input": 1000}, book("0.15"))[1] == price_call(
        {"uncached_input": 1000}, book(0.15)
    )[1]


def test_packaged_book_still_prices_as_before():
    # The fixture book is integer-only, so its numbers must not move.
    _priced, total = price_call({"uncached_input": 1000}, price_book())
    assert total == 3000
