"""Rates are read exactly, with no float in the money path."""

from __future__ import annotations

from decimal import Decimal

from agentcogs.kernel.money import rate_fraction


def test_float_rate_reads_as_its_shortest_decimal():
    assert rate_fraction(0.15) == (3, 20)
    assert rate_fraction(2.5) == (5, 2)
    assert rate_fraction(0.075) == (3, 40)


def test_string_and_decimal_rates():
    assert rate_fraction("0.15") == (3, 20)
    assert rate_fraction(Decimal("0.15")) == (3, 20)


def test_integer_rate():
    assert rate_fraction(3) == (3, 1)


def test_negative_rate_is_refused():
    import pytest

    with pytest.raises(ValueError):
        rate_fraction(-1)
