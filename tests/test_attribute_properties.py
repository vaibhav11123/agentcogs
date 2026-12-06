"""Property test: random nested cache trees allocate with split_equal as the reference."""

from __future__ import annotations

import json
import random
from pathlib import Path

from agentcogs.kernel import allocate_case, price_call, split_equal
from agentcogs.kernel.attribute import ROLE_TO_LANE

FIXTURE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "kernel" / "price_book_fixture_v1.json").read_text()
)
LANES = (
    "uncached_input",
    "cache_read",
    "cache_write_5m",
    "cache_write_1h",
    "cache_write_30m",
    "cache_write_12h",
    "output",
    "reasoning",
)
MAX_DEPTH = 4
MAX_CALLS = 6
RUNS = 400


def _intervals(rng: random.Random, start: int, end: int, count: int) -> list[tuple[int, int]]:
    """Non-overlapping intervals strictly inside [start, end)."""
    room = end - start - 1
    if room < 2 * count:
        return []
    points = sorted(rng.sample(range(start + 1, end), 2 * count))
    return [(points[i], points[i + 1]) for i in range(0, len(points), 2)]


def _random_case(rng: random.Random) -> dict:
    call_ids = [f"c{i}" for i in range(rng.randint(1, MAX_CALLS))]
    lanes = {
        call_id: {
            **{lane: 0 for lane in LANES},
            "uncached_input": rng.randint(0, 5000),
            "cache_read": rng.randint(0, 5000),
            "output": rng.randint(0, 2000),
        }
        for call_id in call_ids
    }
    free_roles = list(ROLE_TO_LANE)
    rng.shuffle(free_roles)
    segments: list[dict] = []

    def add(parent: dict | None, prefix: str, start: int, end: int, depth: int) -> None:
        uses = rng.sample(call_ids, rng.randint(1, len(call_ids)))
        writer = rng.choice(uses)
        segment = {
            "segment_id": f"s{len(segments)}",
            "parent_id": parent["segment_id"] if parent else None,
            "prefix_key": prefix,
            "start": start,
            "end": end,
            "uses": uses,
        }
        if free_roles and rng.random() < 0.5:
            role = free_roles.pop()
            segment["role"] = role
            lanes[writer][ROLE_TO_LANE[role]] = rng.randint(1, 5000)
        else:
            segment["role"] = "write_5m"
            segment["writers"] = [writer]
            segment["write_micro_override"] = rng.randint(0, 100_000)
        segments.append(segment)
        if depth < MAX_DEPTH:
            for child_start, child_end in _intervals(rng, start, end, rng.randint(0, 2)):
                add(segment, prefix, child_start, child_end, depth + 1)

    for index in range(rng.randint(1, 2)):
        add(None, f"p{index}", 0, 10_000, 1)
    calls = [{"call_id": call_id, "lanes": lanes[call_id]} for call_id in call_ids]
    return {"id": "random", "calls": calls, "segments": segments}


def _depth(segment: dict, by_id: dict) -> int:
    depth = 1
    while segment["parent_id"] is not None:
        segment = by_id[segment["parent_id"]]
        depth += 1
    return depth


def test_random_nested_trees_conserve_and_match_split_equal():
    for seed in range(RUNS):
        case = _random_case(random.Random(seed))
        by_id = {segment["segment_id"]: segment for segment in case["segments"]}
        assert max(_depth(segment, by_id) for segment in case["segments"]) <= MAX_DEPTH
        assert len(case["calls"]) <= MAX_CALLS

        got = allocate_case(case, FIXTURE)
        assert got["mode"] == "shapley", seed

        base = {call["call_id"]: price_call(call["lanes"], FIXTURE)[1] for call in case["calls"]}
        for segment in case["segments"]:
            if "write_micro_override" in segment:
                base[segment["writers"][0]] += segment["write_micro_override"]
        assert got["incurred_micro"] == base, seed

        assert sum(got["allocated_micro"].values()) == sum(got["incurred_micro"].values()), seed
        assert all(value >= 0 for value in got["allocated_micro"].values()), seed

        assert set(got["share_micro"]) == set(by_id), seed
        for segment_id, shares in got["share_micro"].items():
            amount = got["write_micro"][segment_id]
            assert shares == split_equal(amount, by_id[segment_id]["uses"]), seed
            assert sum(shares.values()) == amount, seed
            assert all(share >= 0 for share in shares.values()), seed
            assert max(shares.values()) - min(shares.values()) <= 1, seed
