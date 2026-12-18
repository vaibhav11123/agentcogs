"""Integer micro-USD rounding. No remainder is carried to the next lane."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

_INT64_MAX = 2**63 - 1


def mul_div_round_half_up(numer: int, denom: int) -> int:
    if denom <= 0:
        raise ValueError("denom")
    if numer < 0:
        raise ValueError("LANE_NEGATIVE")
    if numer > _INT64_MAX:
        raise ValueError("AMOUNT_OVERFLOW")
    quotient, remainder = divmod(numer, denom)
    if remainder * 2 >= denom:
        quotient += 1
    return quotient


def rate_fraction(value) -> tuple[int, int]:
    """An exact (numerator, denominator) for a rate, with no float in the path.

    A book may carry a rate as an int, a string, a Decimal or a float. A float is
    read through its shortest repr, so 0.15 becomes 3/20 rather than the binary
    approximation of 0.15. A fractional rate used to be truncated to an int, which
    billed 0.15 as 0 - every call free - and 2.5 as 2.
    """
    if isinstance(value, bool):
        raise ValueError("rate")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("rate")
        return value, 1
    if isinstance(value, float):
        value = repr(value)
    if isinstance(value, Decimal):
        decimal = value
    elif isinstance(value, str):
        try:
            decimal = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError("rate") from exc
    else:
        raise ValueError("rate")
    if decimal < 0:
        raise ValueError("rate")
    return decimal.as_integer_ratio()


def lane_micro_fraction(
    tokens: int, rate_num: int, rate_den: int, num: int, den: int
) -> int:
    """tokens x rate (rate_num/rate_den) x lane factor (num/den), in micro-USD."""
    if tokens < 0:
        raise ValueError("LANE_NEGATIVE")
    if rate_den <= 0 or den <= 0:
        raise ValueError("denom")
    numer = tokens * rate_num * num
    if numer > _INT64_MAX:
        raise ValueError("AMOUNT_OVERFLOW")
    return mul_div_round_half_up(numer, rate_den * den)


def lane_micro(tokens: int, usd_per_million: int, num: int, den: int) -> int:
    """Integer-rate form, kept for callers that already hold an int."""
    return lane_micro_fraction(tokens, int(usd_per_million), 1, num, den)
