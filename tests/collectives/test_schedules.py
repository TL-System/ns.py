"""Run small collectives with one set of contributing ranks per byte."""

from collections.abc import Callable
from functools import partial
from graphlib import TopologicalSorter
from random import Random

import pytest

from ns.collectives import (
    Message,
    halving_doubling_all_reduce,
    hierarchical_all_reduce,
    ring_all_gather,
    ring_all_reduce,
    ring_broadcast,
    ring_reduce_scatter,
)


def execute(
    messages: list[Message], ranks: int, size: int, seed: int
) -> list[list[set[int]]]:
    """Complete one randomly chosen ready message at a time, without barriers."""
    data = [[{rank} for _ in range(size)] for rank in range(ranks)]
    for i, m in enumerate(messages):
        assert m.id == i
        assert 0 <= m.src < ranks and 0 <= m.dst < ranks and m.src != m.dst
        assert 0 <= m.offset < m.offset + m.size <= size
        assert len(set(m.after)) == len(m.after)
        assert all(0 <= pred < len(messages) for pred in m.after)

    rng = Random(seed)
    dag = TopologicalSorter({m.id: m.after for m in messages})
    dag.prepare()  # Raises CycleError even for a cycle outside the first ready set.
    ready: list[int] = []
    while dag.is_active():
        ready.extend(dag.get_ready())
        m = messages[ready.pop(rng.randrange(len(ready)))]
        for i in range(m.offset, m.offset + m.size):
            incoming = data[m.src][i]
            if m.reduce:
                assert data[m.dst][i].isdisjoint(incoming), "duplicate contribution"
                data[m.dst][i] = data[m.dst][i] | incoming
            else:
                data[m.dst][i] = incoming
        dag.done(m.id)
    return data


def check_all_reduce(messages: list[Message], ranks: int, size: int) -> None:
    for seed in range(5):
        data = execute(messages, ranks, size, seed)
        assert data == [[set(range(ranks))] * size] * ranks
    for reduce in (True, False):
        assert sum(m.size for m in messages if m.reduce == reduce) == (ranks - 1) * size


@pytest.mark.parametrize("ranks", [1, 2, 3, 5])
@pytest.mark.parametrize("size", [0, 1, 3, 15, 17])
def test_ring_phases(ranks: int, size: int) -> None:
    # Equal-sized blocks with the remainder on the last rank.
    width = size // ranks
    owners = [r for r in range(ranks - 1) for _ in range(width)]
    owners += [ranks - 1] * (size - len(owners))
    scatter = ring_reduce_scatter(ranks, size)
    gather = ring_all_gather(ranks, size)
    for seed in range(5):
        reduced = execute(scatter, ranks, size, seed)
        for i, owner in enumerate(owners):
            assert reduced[owner][i] == set(range(ranks))
            assert sum(len(row[i]) == ranks for row in reduced) == 1
        gathered = execute(gather, ranks, size, seed)
        assert gathered == [[{r} for r in owners]] * ranks

    for phase in (scatter, gather):
        assert len(phase) == (ranks - 1) * len(set(owners))
        assert sum(m.size for m in phase) == (ranks - 1) * size
        assert all(m.dst == (m.src + 1) % ranks for m in phase)
        for rank in range(ranks):
            # The only block never sent is the one that ends its trip here.
            last = rank if phase is scatter else (rank + 1) % ranks
            sent = [m for m in phase if m.src == rank]
            assert len(sent) == len(set(owners) - {last})
            assert sum(m.size for m in sent) == size - owners.count(last)
    assert all(m.reduce for m in scatter)
    assert all(not m.reduce for m in gather)
    combined = ring_all_reduce(ranks, size)
    assert len(combined) == len(scatter) + len(gather)
    check_all_reduce(combined, ranks, size)


@pytest.mark.parametrize("ranks, root", [(1, 0), (2, 1), (5, 2)])
def test_broadcast(ranks: int, root: int) -> None:
    messages = ring_broadcast(ranks, 7, root=root)
    assert len(messages) == ranks - 1
    for step, m in enumerate(messages):
        assert (m.src, m.dst) == ((root + step) % ranks, (root + step + 1) % ranks)
        assert m.size == 7 and not m.reduce
        assert m.after == ((step - 1,) if step else ())
    for seed in range(5):
        assert execute(messages, ranks, 7, seed) == [[{root}] * 7] * ranks


@pytest.mark.parametrize("ranks", [1, 2, 4, 8])
@pytest.mark.parametrize("size", [0, 1, 3, 16, 23])
def test_halving_doubling(ranks: int, size: int) -> None:
    check_all_reduce(halving_doubling_all_reduce(ranks, size), ranks, size)


@pytest.mark.parametrize("ranks, gpus", [(1, 1), (4, 1), (4, 4), (6, 2), (6, 3)])
@pytest.mark.parametrize("size", [0, 1, 5, 18, 23])
def test_hierarchy(ranks: int, gpus: int, size: int) -> None:
    messages = hierarchical_all_reduce(ranks, size, gpus_per_server=gpus)
    check_all_reduce(messages, ranks, size)
    routed = [m for m in messages if m.src // gpus != m.dst // gpus]
    assert all(m.src % gpus == m.dst % gpus for m in routed)
    assert sum(m.size for m in routed) == 2 * (ranks // gpus - 1) * size


@pytest.mark.parametrize(
    "schedule, sizes",
    [
        (ring_reduce_scatter, [1000] * 7),
        (ring_all_gather, [1000] * 7),
        (ring_all_reduce, [1000] * 14),
        (halving_doubling_all_reduce, [4000, 2000, 1000, 1000, 2000, 4000]),
        (
            partial(hierarchical_all_reduce, gpus_per_server=2),
            [4000] + [1000] * 6 + [4000],
        ),
    ],
)
def test_per_rank_exchanges(
    schedule: Callable[[int, int], list[Message]], sizes: list[int]
) -> None:
    messages = schedule(8, 8000)
    for rank in range(8):
        sends = [m for m in messages if m.src == rank]
        arrivals = [m for m in messages if m.dst == rank]
        assert [m.size for m in sends] == [m.size for m in arrivals] == sizes
        assert sends[0].after == ()
        for i in range(1, len(sends)):
            assert set(sends[i].after) == {sends[i - 1].id, arrivals[i - 1].id}


def test_halving_pairs_by_doubling_distance_then_retraces_the_path() -> None:
    messages = halving_doubling_all_reduce(8, 8000)
    sends = [m for m in messages if m.src == 3]
    assert [m.dst for m in sends] == [2, 1, 7, 7, 1, 2]
    assert [m.reduce for m in sends] == [True] * 3 + [False] * 3


def test_invalid_dimensions() -> None:
    with pytest.raises(ValueError, match="ranks"):
        ring_all_reduce(0, 10)
    with pytest.raises(ValueError, match="size"):
        ring_all_gather(3, -1)
    with pytest.raises(ValueError, match="root"):
        ring_broadcast(3, 10, root=3)
    with pytest.raises(ValueError, match="power of two"):
        halving_doubling_all_reduce(3, 10)
    for gpus in (0, 3):
        with pytest.raises(ValueError, match="gpus_per_server"):
            hierarchical_all_reduce(4, 10, gpus_per_server=gpus)
