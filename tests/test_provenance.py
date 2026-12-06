"""Every cost carries a provenance label. Unknown has no amount."""

import pytest

from agentcogs.localstore import price_book
from agentcogs.provenance import LABELS, UNKNOWN, cost_record, priced_usage


def test_labels_are_the_documented_set():
    assert LABELS == (
        "provider_reported",
        "usage_priced",
        "estimated",
        "allocated",
        "invoice_reconciled",
        "unknown",
    )


@pytest.mark.parametrize("label", [label for label in LABELS if label != UNKNOWN])
def test_known_labels_keep_zero_as_zero(label):
    assert cost_record(0, label) == {"incurred_micro": 0, "provenance": label}
    assert cost_record(1234, label)["incurred_micro"] == 1234
    with pytest.raises(ValueError, match="^AMOUNT_MISSING$"):
        cost_record(None, label)


def test_unknown_is_never_stored_as_zero():
    assert cost_record(None, UNKNOWN) == {"incurred_micro": None, "provenance": UNKNOWN}
    with pytest.raises(ValueError, match="^UNKNOWN_HAS_AMOUNT$"):
        cost_record(0, UNKNOWN)
    got = priced_usage("openai", {}, price_book())
    assert got["incurred_micro"] is None
    assert got["incurred_micro"] != 0


def test_unrecognised_label_is_rejected():
    with pytest.raises(ValueError, match="^PROVENANCE_INVALID$"):
        cost_record(0, "guessed")
