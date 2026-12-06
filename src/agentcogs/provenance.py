"""Where a cost number came from. An unknown cost has no amount, never 0."""

from __future__ import annotations

from typing import Any

from ._shekel_compat import has_usage, lanes_from_usage
from .kernel.attribute import price_call

PROVIDER_REPORTED = "provider_reported"
USAGE_PRICED = "usage_priced"
ESTIMATED = "estimated"
ALLOCATED = "allocated"
INVOICE_RECONCILED = "invoice_reconciled"
UNKNOWN = "unknown"

LABELS = (
    PROVIDER_REPORTED,
    USAGE_PRICED,
    ESTIMATED,
    ALLOCATED,
    INVOICE_RECONCILED,
    UNKNOWN,
)


def cost_record(micro: int | None, provenance: str) -> dict:
    if provenance not in LABELS:
        raise ValueError("PROVENANCE_INVALID")
    if provenance == UNKNOWN:
        if micro is not None:
            raise ValueError("UNKNOWN_HAS_AMOUNT")
        return {"incurred_micro": None, "provenance": UNKNOWN}
    if micro is None:
        raise ValueError("AMOUNT_MISSING")
    return {"incurred_micro": int(micro), "provenance": provenance}


def priced_usage(provider: str, usage: Any, book: dict) -> dict:
    """Price one provider usage object. Missing usage is unknown, with no lanes."""
    if not has_usage(usage):
        return {**cost_record(None, UNKNOWN), "lanes": None}
    lanes = lanes_from_usage(provider, usage)
    _priced, micro = price_call(lanes, book)
    return {**cost_record(micro, USAGE_PRICED), "lanes": lanes}
