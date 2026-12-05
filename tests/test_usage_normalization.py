"""Provider usage becomes exclusive lanes and OpenTelemetry GenAI usage attributes."""

from agentcogs._shekel_compat import genai_usage, has_usage, lanes_from_usage
from agentcogs.localstore import price_book
from agentcogs.provenance import UNKNOWN, USAGE_PRICED, priced_usage
from agentcogs.provider_watch import priced_calls

ANTHROPIC = {
    "input_tokens": 500,
    "cache_read_input_tokens": 2000,
    "cache_creation_input_tokens": 1500,
    "output_tokens": 30,
}


def test_anthropic_input_tokens_are_inclusive_of_cache():
    lanes = lanes_from_usage("anthropic", ANTHROPIC)
    assert lanes["uncached_input"] == 500
    assert lanes["cache_read"] == 2000
    assert lanes["cache_write_5m"] == 1500
    attrs = genai_usage(lanes)
    assert attrs["gen_ai.usage.input_tokens"] == 4000
    assert attrs["gen_ai.usage.cache_read.input_tokens"] == 2000
    assert attrs["gen_ai.usage.cache_write.input_tokens"] == 1500
    assert attrs["gen_ai.usage.output_tokens"] == 30


def test_anthropic_ttl_breakdown_sums_into_cache_write():
    usage = {
        "input_tokens": 500,
        "cache_read_input_tokens": 2000,
        "cache_creation_input_tokens": 1500,
        "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 500},
        "output_tokens": 0,
    }
    lanes = lanes_from_usage("anthropic", usage)
    assert (lanes["cache_write_5m"], lanes["cache_write_1h"]) == (1000, 500)
    attrs = genai_usage(lanes)
    assert attrs["gen_ai.usage.input_tokens"] == 4000
    assert attrs["gen_ai.usage.cache_write.input_tokens"] == 1500


def test_openai_cached_tokens_are_a_subset_of_prompt_tokens():
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 7,
        "prompt_tokens_details": {"cached_tokens": 40},
    }
    lanes = lanes_from_usage("openai", usage)
    assert lanes["uncached_input"] == 60
    assert lanes["cache_read"] == 40
    attrs = genai_usage(lanes)
    assert attrs["gen_ai.usage.input_tokens"] == 100
    assert attrs["gen_ai.usage.cache_read.input_tokens"] == 40
    assert attrs["gen_ai.usage.cache_write.input_tokens"] == 0


def test_missing_usage_is_unknown_without_zero_lanes():
    book = price_book()
    for usage in (None, {}, {"total_tokens": None}, {"input_tokens": None}):
        assert not has_usage(usage)
        got = priced_usage("anthropic", usage, book)
        assert got == {"incurred_micro": None, "provenance": UNKNOWN, "lanes": None}
    assert genai_usage(None) == {}
    assert priced_calls([{"provider": "openai", "model": "gpt-4o", "usage": {}}]) is None


def test_reported_zero_usage_stays_zero_and_priced():
    got = priced_usage("anthropic", {"input_tokens": 0, "output_tokens": 0}, price_book())
    assert got["provenance"] == USAGE_PRICED
    assert got["incurred_micro"] == 0
    assert got["lanes"] is not None and set(got["lanes"].values()) == {0}


def test_priced_calls_skips_unknown_usage_but_keeps_call_ids():
    priced = priced_calls(
        [
            {"provider": "anthropic", "model": "claude-3-5-haiku", "usage": {}},
            {"provider": "anthropic", "model": "claude-3-5-haiku", "usage": ANTHROPIC},
        ]
    )
    assert priced is not None
    assert [call["call_id"] for call in priced["calls"]] == ["c1"]
