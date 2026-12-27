"""Public schedules compared with Days fa99eb32 scalar collective.csv.

Rows follow flow ID. Omit the external start and finish compute groups.
Local predecessors come first, then inbound predecessors.
"""

import pytest

from ns.collectives import (
    double_tree_all_reduce,
    halving_doubling_all_reduce,
    hierarchical_all_reduce,
    nvls_all_reduce,
    ring_all_gather,
    ring_all_reduce,
    ring_broadcast,
    ring_reduce_scatter,
)


def test_days_ring_chunks_and_dependencies() -> None:
    # Three ranks and 1,501 bytes from the ring_allreduce fixture.
    messages = ring_all_reduce(3, 1501)
    assert [(m.src, m.dst, m.offset, m.size, m.after) for m in messages] == [
        (0, 1, 0, 500, ()),
        (0, 1, 1000, 501, (0, 4)),
        (1, 2, 500, 500, ()),
        (1, 2, 0, 500, (2, 0)),
        (2, 0, 1000, 501, ()),
        (2, 0, 500, 500, (4, 2)),
        (0, 1, 500, 500, (1, 5)),
        (0, 1, 0, 500, (6, 10)),
        (1, 2, 1000, 501, (3, 1)),
        (1, 2, 500, 500, (8, 6)),
        (2, 0, 0, 500, (5, 3)),
        (2, 0, 1000, 501, (10, 8)),
    ]
    assert ring_reduce_scatter(3, 1501) == messages[:6]
    gather = ring_all_gather(3, 1501)
    assert [m.offset for m in gather] == [0, 1000, 500, 0, 1000, 500]


def test_days_explicit_ring_orders() -> None:
    # Days tests/collective_operations.rs, UniformFloor on two rings.
    channels = [[0, 1, 2, 3], [0, 2, 1, 3]]
    messages = ring_all_gather(4, 16003, channels=channels)
    assert len(messages) == 24
    assert all(m.size == 2000 for m in messages)
    assert [(m.channel, m.dst, m.offset) for m in messages if m.src == 1] == [
        (0, 2, 4000),
        (0, 2, 0),
        (0, 2, 12000),
        (1, 3, 6000),
        (1, 3, 10000),
        (1, 3, 2000),
    ]


def test_days_broadcast_stripes() -> None:
    # Rank orders from Days tests/ring_broadcast.rs, root rank 2.
    orders = [[0, 1, 2, 3, 4], [1, 4, 0, 3, 2]]
    messages = ring_broadcast(5, 5003, root=2, channels=orders)
    assert [(m.src, m.dst, m.offset, m.size, m.after) for m in messages] == [
        (0, 1, 0, 2501, (3,)),
        (2, 3, 0, 2501, ()),
        (3, 4, 0, 2501, (1,)),
        (4, 0, 0, 2501, (2,)),
        (0, 3, 2501, 2502, (7,)),
        (1, 4, 2501, 2502, (6,)),
        (2, 1, 2501, 2502, ()),
        (4, 0, 2501, 2502, (5,)),
    ]


def test_days_recursive_and_hierarchical_exchanges() -> None:
    # With two ranks on each of two servers both algorithms have the
    # same exchanges. Rank 1's second scatter waits for 1->0 and 0->1.
    for messages, channel in (
        (halving_doubling_all_reduce(4, 2000), 0),
        (hierarchical_all_reduce(4, 2000, gpus_per_server=2), 131074),
    ):
        assert {m.channel for m in messages} == {channel}
        assert [
            (m.id, m.dst, m.offset, m.size, m.after) for m in messages if m.src == 1
        ] == [
            (2, 0, 0, 1000, ()),
            (3, 3, 1500, 500, (2, 0)),
            (10, 3, 1000, 500, (3, 7)),
            (11, 0, 1000, 1000, (10, 14)),
        ]


def test_days_odd_tree_joins() -> None:
    # Five ranks from Days tests/tree_all_reduce.rs, with flow IDs from
    # the scalar run. Rank 0 is the first root and a relay on channel 1.
    messages = double_tree_all_reduce(5, 2001)
    assert [(m.src, m.dst, m.after) for m in messages] == [
        (1, 2, ()),
        (2, 4, (0, 2)),
        (3, 2, ()),
        (4, 0, (1,)),
        (0, 1, (6,)),
        (2, 3, ()),
        (3, 0, (5, 7)),
        (4, 3, ()),
        (0, 4, (3,)),
        (2, 3, (11,)),
        (2, 1, (11,)),
        (4, 2, (8,)),
        (0, 3, (13,)),
        (1, 0, (4,)),
        (3, 4, (12,)),
        (3, 2, (12,)),
    ]
    assert [m.size for m in messages] == ([1000] * 4 + [1001] * 4) * 2


def test_days_nvls_heads_and_tail() -> None:
    # Days tests/nvls.rs. Each private reduction timer joins one stripe's
    # contributions. Its completion enables all three deliveries together.
    messages = nvls_all_reduce(4, 151073, heads=[2, 0], chunk_bytes=65536)
    slots = [(2, 0, 65536), (0, 65536, 65536), (2, 131072, 16384), (0, 147456, 3617)]
    assert len(messages) == 24
    for i, (head, offset, width) in enumerate(slots):
        peers = [rank for rank in range(4) if rank != head]
        stripe = [m for m in messages if m.channel == 4 + i]
        assert all((m.offset, m.size) == (offset, width) for m in stripe)
        up, down = stripe[:3], stripe[3:]
        assert [m.src for m in up] == [m.dst for m in down] == peers
        assert all(m.dst == head and m.reduce and not m.after for m in up)
        for m in down:
            assert m.src == head and not m.reduce
            assert m.after == tuple(p.id for p in up)


@pytest.mark.parametrize(
    "size, stripes",
    [(1, 1), (16384, 1), (16385, 2), (40000, 2), (131072, 2), (131073, 3), (151073, 4)],
)
def test_days_nvls_omits_empty_slots(size: int, stripes: int) -> None:
    messages = nvls_all_reduce(4, size, heads=[2, 0], chunk_bytes=65536)
    assert len(messages) == stripes * 6
