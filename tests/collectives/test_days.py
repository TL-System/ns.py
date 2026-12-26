"""Public schedules compared with Days fa99eb32 scalar collective.csv.

Rows follow flow ID. Omit the external start and finish compute groups.
Local predecessors come first, then inbound predecessors.
"""

from ns.collectives import (
    halving_doubling_all_reduce,
    hierarchical_all_reduce,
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
        (0, 2, 4000), (0, 2, 0), (0, 2, 12000),
        (1, 3, 6000), (1, 3, 10000), (1, 3, 2000),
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
