"""Per-packet path choices use a zero-based send ordinal."""

import random
from collections import Counter

import pytest

from ns.topos import fattree, rail, routing
from ns.topos.routing import all_shortest_paths, spray


@pytest.mark.parametrize("mode", ["round_robin", "random", "permute"])
def test_spraying_is_replayable_in_any_order(mode: str) -> None:
    paths = all_shortest_paths(fattree.build(4), 20, 35)
    original = [path.copy() for path in paths]
    state = random.getstate()
    packets = range(32)
    sent = [spray(paths, 7, n, mode, seed=13) for n in packets]
    for n in reversed(packets):
        assert spray(paths, 7, n, mode, seed=13) == sent[n]
    assert all(path in original for path in sent)
    assert paths == original
    assert random.getstate() == state

    # Different seeds and different flows can start on different paths.
    assert len({tuple(spray(paths, 7, 0, mode, seed=i)) for i in range(16)}) > 1
    assert len({tuple(spray(paths, i, 0, mode, seed=13)) for i in range(16)}) > 1


def test_round_robin_wraps_in_path_order() -> None:
    paths = all_shortest_paths(rail.build(8, 2, 2, 3), 0, 4)
    sent = [spray(paths, 2, n, mode="round_robin", seed=7) for n in range(12)]
    start = paths.index(sent[0])
    assert sent == [paths[(start + n) % 3] for n in range(12)]


def test_random_spraying_draws_with_replacement() -> None:
    paths = all_shortest_paths(fattree.build(4), 20, 35)
    sent = [tuple(spray(paths, 3, n, "random", seed=5)) for n in range(8192)]
    assert any(a == b for a, b in zip(sent, sent[1:]))
    counts = Counter(sent)
    for path in paths:
        assert counts[tuple(path)] == pytest.approx(2048, rel=0.1)


@pytest.mark.parametrize(
    "paths",
    [
        all_shortest_paths(fattree.build(8), 80, 207),
        all_shortest_paths(rail.build(8, 2, 2, 3), 0, 4),
    ],
    ids=["fat-tree", "rail"],
)
def test_permutation_uses_every_path_once_each_round(paths: list[list[int]]) -> None:
    size = len(paths)
    rounds = []
    for start in range(0, 8 * size, size):
        order = [
            spray(paths, 3, n, "permute", seed=12)
            for n in range(start, start + size)
        ]
        assert sorted(order) == paths
        rounds.append(order)
    assert any(order != rounds[0] for order in rounds[1:])


@pytest.mark.parametrize("mode", ["round_robin", "random", "permute"])
def test_single_path_and_empty_path_set(mode: str) -> None:
    paths = all_shortest_paths(rail.build(8, 2, 2, 3), 0, 2)
    assert spray(paths, 19, 123, mode) == [0, 12, 2]
    with pytest.raises(ValueError, match="path"):
        spray([], 19, 123, mode)


def test_spraying_requires_a_send_ordinal_and_known_mode() -> None:
    paths = all_shortest_paths(fattree.build(4), 20, 35)
    with pytest.raises(ValueError, match="packet_number"):
        spray(paths, 1, -1)
    with pytest.raises(ValueError, match="mode"):
        spray(paths, 1, 0, "unknown")
    with pytest.raises(ValueError, match="mode"):
        spray(paths, 1, 0, "feedback")


@pytest.mark.parametrize(
    "mode, expected",
    [
        ("random", [1, 1, 2, 2, 1, 1, 3, 2]),
        ("permute", [3, 0, 1, 2, 1, 0, 3, 2]),
    ],
)
def test_days_spray_paths(mode: str, expected: list[int]) -> None:
    # Days fa99eb32 scalar, spray_random and spray_permute fixtures.
    # Days hosts 0 and 6 are on edges 0 and 6, like ns.py hosts 20 and 32.
    paths = all_shortest_paths(fattree.build(4), 20, 32)
    key = 7044965913799401231
    assert [spray(paths, key, n, mode, seed=7)[3] for n in range(8)] == expected


def test_days_spray_flow_keys() -> None:
    # rng_state and flow_key pairs from scalar state.txt.
    assert routing.spray_flow_key(7, 945238140537774391, 0, 6) == 7044965913799401231
    assert routing.spray_flow_key(42, 11896437106005821406, 0, 3) == 88340425746084185
    assert routing.spray_flow_key(77, 2732325239732177419, 0, 4) == 18363411844174210256


@pytest.mark.parametrize(
    "mode, cores, spines",
    [
        (
            "random",
            [4, 5, 2, 2, 4, 2, 4, 1, 2, 6, 8, 0, 2, 1, 3, 6, 4, 6],
            [2, 1, 0, 1, 1, 1],
        ),
        (
            "permute",
            [3, 4, 5, 6, 7, 8, 0, 1, 2, 5, 4, 3, 2, 1, 0, 8, 7, 6],
            [0, 1, 2, 0, 1, 2],
        ),
    ],
)
def test_days_non_power_of_two_spraying(
    mode: str, cores: list[int], spines: list[int]
) -> None:
    # Days tests/spray_witness.rs k6_toml and rail_toml run in both modes.
    paths = all_shortest_paths(fattree.build(6), 45, 54)
    for n, core in enumerate(cores):
        assert spray(paths, 88340425746084185, n, mode, seed=42)[3] == core
    paths = all_shortest_paths(rail.build(8, 4, 1, 3), 0, 4)
    for n, spine in enumerate(spines):
        assert spray(paths, 18363411844174210256, n, mode, seed=77)[2] == 18 + spine
