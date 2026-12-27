"""Run small collectives with one set of contributing ranks per byte."""

from collections.abc import Callable
from functools import partial
from graphlib import TopologicalSorter
from random import Random

import pytest

from ns.collectives import (
    Message,
    all_to_all,
    double_tree_all_reduce,
    expert_all_to_all,
    halving_doubling_all_reduce,
    hierarchical_all_reduce,
    nvls_all_reduce,
    ring_all_gather,
    ring_all_reduce,
    ring_broadcast,
    ring_reduce_scatter,
    send_recv,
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
            # Days starts a scatter with the sender's own block, so the
            # fully reduced block finishes one hop short of its origin.
            assert reduced[(owner - 1) % ranks][i] == set(range(ranks))
            assert sum(len(row[i]) == ranks for row in reduced) == 1
        gathered = execute(gather, ranks, size, seed)
        assert gathered == [[{r} for r in owners]] * ranks

    for phase in (scatter, gather):
        assert len(phase) == (ranks - 1) * len(set(owners))
        assert sum(m.size for m in phase) == (ranks - 1) * size
        assert all(m.dst == (m.src + 1) % ranks for m in phase)
        for rank in range(ranks):
            # The only block never sent is the one that ends its trip here.
            last = (rank + 1) % ranks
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
    path = sorted(messages, key=lambda m: (m.src - root) % ranks)
    for step, m in enumerate(path):
        assert (m.src, m.dst) == ((root + step) % ranks, (root + step + 1) % ranks)
        assert m.size == 7 and not m.reduce
        assert m.after == ((path[step - 1].id,) if step else ())
    for seed in range(5):
        assert execute(messages, ranks, 7, seed) == [[{root}] * 7] * ranks


def test_independent_channels() -> None:
    rings = [[0, 1, 2, 3], [1, 0, 3, 2]]
    messages = ring_all_reduce(4, 16, channels=rings)
    check_all_reduce(messages, 4, 16)
    for m in messages:
        assert all(messages[p].channel == m.channel for p in m.after)

    broadcast = ring_broadcast(4, 17, root=3, channels=rings)
    for seed in range(5):
        assert execute(broadcast, 4, 17, seed) == [[{3}] * 17] * 4


@pytest.mark.parametrize("channels", [[], [[0, 1, 1]], [[0, 2]], [[1, 2, 3]]])
def test_invalid_channels(channels: list[list[int]]) -> None:
    with pytest.raises(ValueError, match="channel"):
        ring_broadcast(3, 12, channels=channels)
    with pytest.raises(ValueError, match="channel"):
        ring_all_reduce(3, 12, channels=channels)


def test_channels_require_nonempty_stripes() -> None:
    channels = [[0, 1], [1, 0]]
    with pytest.raises(ValueError, match="channel"):
        ring_all_gather(2, 3, channels=channels)
    with pytest.raises(ValueError, match="channel"):
        ring_broadcast(2, 1, channels=channels)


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
    by_rank = [[m for m in messages if m.src == r] for r in range(8)]
    # Message IDs group sends by rank. Peers can change between steps.
    rounds = list(zip(*by_rank, strict=True))
    for rank, sends in enumerate(by_rank):
        arrivals = [m for step in rounds for m in step if m.dst == rank]
        assert [m.size for m in sends] == [m.size for m in arrivals] == sizes
        assert sends[0].after == ()
        for i in range(1, len(sends)):
            assert set(sends[i].after) == {sends[i - 1].id, arrivals[i - 1].id}


def test_halving_pairs_by_doubling_distance_then_retraces_the_path() -> None:
    messages = halving_doubling_all_reduce(8, 8000)
    sends = [m for m in messages if m.src == 3]
    assert [m.dst for m in sends] == [2, 1, 7, 7, 1, 2]
    assert [m.reduce for m in sends] == [True] * 3 + [False] * 3


@pytest.mark.parametrize("ranks", [1, 2, 3, 5, 6, 8, 9])
@pytest.mark.parametrize("size", [0, 1, 14, 17])
def test_double_tree(ranks: int, size: int) -> None:
    messages = double_tree_all_reduce(ranks, size)
    check_all_reduce(messages, ranks, size)
    assert len(messages) == 2 * (ranks - 1) * min(2, size)
    # An odd tree's rotation lets rank 0 relay both stripes. Siblings
    # still send in parallel and no rank has more than two sends down.
    for rank in range(ranks):
        down = [m for m in messages if m.src == rank and not m.reduce]
        assert len(down) <= 2
        stripes = {m.offset for m in down}
        assert len(stripes) <= 1 or (rank == 0 and ranks % 2 == 1)
        for offset in stripes:
            assert len({m.after for m in down if m.offset == offset}) == 1


def test_mirrored_tree_edges_and_bytes() -> None:
    messages = double_tree_all_reduce(8, 21)
    first = {(0, 4), (4, 2), (4, 6), (2, 1), (2, 3), (6, 5), (6, 7)}
    second = {(7 - parent, 7 - child) for parent, child in first}
    for offset, width, tree in [(0, 10, first), (10, 11, second)]:
        stripe = [m for m in messages if m.offset == offset]
        assert {(m.src, m.dst) for m in stripe if not m.reduce} == tree
        assert {(m.dst, m.src) for m in stripe if m.reduce} == tree
        for rank in range(8):
            degree = sum(rank in edge for edge in tree)
            sends = [m for m in stripe if m.src == rank]
            assert len(sends) == degree
            assert sum(m.size for m in sends) == degree * width
            children = {m.id for m in stripe if m.dst == rank and m.reduce}
            parent = {m.id for m in stripe if m.dst == rank and not m.reduce}
            for m in sends:
                assert set(m.after) == (children if m.reduce else parent or children)


def test_odd_tree_rotates_the_second_stripe() -> None:
    messages = double_tree_all_reduce(5, 2001)
    assert len(messages) == 16
    assert sum(m.size for m in messages) == 16008
    first = {(m.src, m.dst) for m in messages if m.reduce and m.offset == 0}
    second = {(m.src, m.dst) for m in messages if m.reduce and m.offset == 1000}
    assert second == {((src + 1) % 5, (dst + 1) % 5) for src, dst in first}


def test_tree_server_chains_and_repeated_pairs() -> None:
    messages = double_tree_all_reduce(6, 23, channels=4, gpus_per_server=2)
    check_all_reduce(messages, 6, 23)
    for channel in range(4):
        up = [m for m in messages if m.channel == channel and m.reduce]
        assert [(m.src, m.dst) for m in up if m.src % 2] == [(1, 0), (3, 2), (5, 4)]
        assert all(m.offset == 5 * channel for m in up)
        assert all(m.size == (8 if channel == 3 else 5) for m in up)
        assert all(messages[p].channel == channel for m in up for p in m.after)


@pytest.mark.parametrize("channels", [0, 1, 3, -2])
def test_tree_channels_come_in_pairs(channels: int) -> None:
    with pytest.raises(ValueError, match="channels"):
        double_tree_all_reduce(4, 100, channels=channels)


@pytest.mark.parametrize("ranks, head", [(1, 0), (2, 1), (5, 2)])
@pytest.mark.parametrize("size", [0, 1, 17])
def test_nvls(ranks: int, head: int, size: int) -> None:
    messages = nvls_all_reduce(ranks, size, head=head)
    check_all_reduce(messages, ranks, size)
    peers = set(range(ranks)) - {head} if size else set()
    up = [m for m in messages if m.reduce]
    down = [m for m in messages if not m.reduce]
    assert len(up) == len(down) == len(peers)
    assert {m.src for m in up} == {m.dst for m in down} == peers
    assert all(m.size == size for m in messages)
    assert all(m.dst == head and not m.after for m in up)
    for m in down:
        assert m.src == head
        assert set(m.after) == {u.id for u in up}


@pytest.mark.parametrize("heads", [[], [1, 1], [1, 4], [-1, 0]])
def test_nvls_needs_distinct_heads(heads: list[int]) -> None:
    with pytest.raises(ValueError, match="head"):
        nvls_all_reduce(4, 101, heads=heads)


def test_nvls_several_rounds() -> None:
    messages = nvls_all_reduce(5, 35, heads=[4, 0, 2], chunk_bytes=4)
    check_all_reduce(messages, 5, 35)
    with pytest.raises(ValueError, match="chunk"):
        nvls_all_reduce(5, 35, chunk_bytes=0)


def test_send_recv() -> None:
    messages = send_recv(2, 9)
    assert messages == [Message(0, 0, 1, 9, ())]
    assert execute(messages, 2, 9, seed=0) == [[{0}] * 9] * 2
    assert send_recv(2, 0) == []
    with pytest.raises(ValueError, match="two ranks"):
        send_recv(3, 9)


def check_dispatch(messages: list[Message], rows: list[list[int]]) -> None:
    """Row i lists the bytes from i to each destination, including local data."""
    assert [m.id for m in messages] == list(range(len(messages)))
    assert all(not m.after and not m.reduce for m in messages)
    # Days orders stages by source and then forward distance around the ring.
    order = [(m.src, (m.dst - m.src) % len(rows)) for m in messages]
    assert order == sorted(order)
    received = {(m.dst, m.src): (m.offset, m.size) for m in messages}
    assert len(received) == len(messages)
    for src, row in enumerate(rows):
        sent = [m for m in messages if m.src == src]
        assert sum(m.size for m in sent) == sum(row) - row[src]
        for dst, count in enumerate(row):
            if dst != src and count:
                assert received.pop((dst, src)) == (0, count)
    assert not received


@pytest.mark.parametrize("ranks", [1, 2, 4, 5])
@pytest.mark.parametrize("size", [0, 1, 3, 20, 23, 8002])
def test_all_to_all(ranks: int, size: int) -> None:
    messages = all_to_all(ranks, size)
    # Days tests/collective_operations.rs sends 2,000 per pair for 8,002
    # bytes on four ranks. Below one byte per rank, retain the ns.py tail.
    width, extra = divmod(size, ranks)
    row = [width] * ranks
    if not width:
        row[-1] = extra
    check_dispatch(messages, [row] * ranks)
    assert len(messages) == (ranks - 1) * sum(n > 0 for n in row)
    assert sum(m.size for m in messages) == (ranks - 1) * sum(row)


def test_seeded_expert_routes() -> None:
    # Days scalar, Zipf1, seed 7, matrix/group 0. The extra byte follows
    # the first draw (the same one as a one-token, topk=1 dispatch).
    messages = expert_all_to_all(4, 17, seed=7, tokens=2, experts_per_rank=1)
    check_dispatch(messages, [[4, 8, 0, 5], [9, 4, 4, 0], [4, 0, 4, 9], [4, 0, 8, 5]])
    assert messages == expert_all_to_all(4, 17, seed=7, tokens=2, experts_per_rank=1)
    assert messages != expert_all_to_all(4, 17, seed=10, tokens=2, experts_per_rank=1)


@pytest.mark.parametrize(
    "skew, rows",
    [
        ("uniform", [[2, 4, 4, 2], [4, 4, 0, 4], [2, 4, 2, 4], [4, 4, 0, 4]]),
        ("zipf1", [[4, 6, 0, 2], [6, 2, 4, 0], [2, 6, 4, 0], [4, 4, 2, 2]]),
    ],
)
def test_days_expert_matrix_and_combine(skew: str, rows: list[list[int]]) -> None:
    # Days executor/tests/seeded_experts.rs, two bytes per copy. Restore
    # local counts from the 12-byte row totals to check wire conservation.
    dispatch = partial(
        expert_all_to_all,
        4,
        12,
        seed=11,
        matrix=3,
        group=1,
        tokens=2,
        topk=3,
        skew=skew,
    )
    check_dispatch(dispatch(), rows)
    check_dispatch(dispatch(transpose=True), [list(row) for row in zip(*rows)])


def test_expert_copies_coalesce_by_destination() -> None:
    # Selecting all six experts gives each rank two copies for every token.
    messages = expert_all_to_all(3, 60, seed=7, tokens=2, topk=6)
    check_dispatch(messages, [[20, 20, 20]] * 3)
    assert expert_all_to_all(1, 5, seed=7) == []
    assert expert_all_to_all(4, 0, seed=7) == []
    tiny = expert_all_to_all(4, 1, seed=7, tokens=2, experts_per_rank=1)
    assert {(m.src, m.dst, m.size) for m in tiny} == {(0, 3, 1), (1, 0, 1), (2, 3, 1)}


def test_invalid_expert_routing() -> None:
    with pytest.raises(ValueError, match="skew"):
        expert_all_to_all(4, 32, seed=7, skew="unknown")
    with pytest.raises(ValueError, match="tokens"):
        expert_all_to_all(4, 32, seed=7, tokens=0)
    with pytest.raises(ValueError, match="experts_per_rank"):
        expert_all_to_all(4, 32, seed=7, experts_per_rank=0)
    for topk in (0, 9):
        with pytest.raises(ValueError, match="topk"):
            expert_all_to_all(4, 32, seed=7, topk=topk)


def test_invalid_dimensions() -> None:
    with pytest.raises(ValueError, match="ranks"):
        ring_all_reduce(0, 10)
    with pytest.raises(ValueError, match="size"):
        ring_all_gather(3, -1)
    with pytest.raises(ValueError, match="root"):
        ring_broadcast(3, 10, root=3)
    with pytest.raises(ValueError, match="head"):
        nvls_all_reduce(3, 10, head=-1)
    with pytest.raises(ValueError, match="gpus_per_server"):
        double_tree_all_reduce(4, 10, gpus_per_server=0)
    with pytest.raises(ValueError, match="power of two"):
        halving_doubling_all_reduce(3, 10)
    for gpus in (0, 3):
        with pytest.raises(ValueError, match="gpus_per_server"):
            hierarchical_all_reduce(4, 10, gpus_per_server=gpus)
