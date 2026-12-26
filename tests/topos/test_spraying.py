"""Per-packet path choices use a zero-based send ordinal."""

import random
from collections import Counter

import pytest

from ns.topos import fattree, rail
from ns.topos.routing import all_shortest_paths, spray


@pytest.mark.parametrize("mode", ["round_robin", "random", "permutation"])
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
            spray(paths, 3, n, "permutation", seed=12)
            for n in range(start, start + size)
        ]
        assert sorted(order) == paths
        rounds.append(order)
    assert any(order != rounds[0] for order in rounds[1:])


@pytest.mark.parametrize("mode", ["round_robin", "random", "permutation"])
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
