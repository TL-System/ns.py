"""ECMP choices from Days fa99eb32, expressed with ns.py node IDs."""

import networkx as nx
import pytest

from ns.topos import fattree, rail, routing


@pytest.mark.parametrize(
    "transport, start, priority, expected",
    [
        ("reno", 0, 0, 17723108089572364424),
        ("reno", 10e-6, 0, 13400672591318235993),
        ("cubic", 0, 2, 5832526221818492358),
        ("dctcp", 0, 2, 3253151398646086912),
    ],
)
def test_days_tcp_hash(
    transport: str,
    start: float,
    priority: int,
    expected: int,
) -> None:
    # Days' rng_state with seed 7 XOR ECMP_HAS. The endpoints are host
    # ordinals, independent of the graph labels and the assigned flow ID.
    assert (
        routing.fat_tree_flow_hash(
            0,
            6,
            seed=7,
            packet_size=1000,
            size=2000,
            transport=transport,
            initial_delay=start,
            priority=priority,
        )
        == expected
    )


def test_days_constant_hash_distinguishes_termination_and_duplicates() -> None:
    def key(
        size: int | None = None,
        duration: float | None = None,
        duplicate: int = 0,
    ) -> int:
        return routing.fat_tree_flow_hash(
            0,
            6,
            seed=7,
            priority=2,
            packet_size=1000,
            interval=1e-6,
            size=size,
            duration=duration,
            duplicate=duplicate,
        )

    assert key(size=2000) == 11071010282813666877
    assert key(size=2000, duplicate=1) == 4600157781848087922
    assert key(duration=2e-6) == 15512370105162366237
    with pytest.raises(ValueError, match="size.*duration"):
        key(size=2000, duration=2e-6)
    with pytest.raises(ValueError, match="size.*duration"):
        key()


def test_days_hash_needs_the_transport_and_its_traffic_parameters() -> None:
    with pytest.raises(ValueError, match="transport"):
        routing.fat_tree_flow_hash(0, 1, packet_size=40, size=80, transport="other")
    with pytest.raises(ValueError, match="interval"):
        routing.fat_tree_flow_hash(0, 1, packet_size=40, size=80)
    with pytest.raises(ValueError, match="size"):
        routing.fat_tree_flow_hash(0, 1, packet_size=40, duration=1, transport="reno")


@pytest.mark.parametrize(
    "k, flow_hash, path",
    [
        (4, 17723108089572364424, [20, 6, 4, 0, 16, 18, 32]),
        (4, 13400672591318235993, [20, 6, 5, 2, 17, 18, 32]),
        (6, 17723108089572364424, [45, 12, 11, 7, 23, 24, 63]),
        (6, 13400672591318235993, [45, 12, 9, 2, 21, 24, 63]),
        (6, 13249489047061307438, [45, 12, 11, 14, 51]),
        (6, 2155953099718917539, [45, 12, 46]),
    ],
)
def test_days_fat_tree_paths(k: int, flow_hash: int, path: list[int]) -> None:
    # Scalar ecmp_fat_tree, seed 7, TCP 0->6, 0->2 and 0->18. Read the
    # hashes as rng_state in the same run with seed XOR 0x45434d505f484153.
    graph = fattree.build(k)
    paths = routing.all_shortest_paths(graph, path[0], path[-1])
    assert routing.fat_tree_ecmp(paths, flow_hash) == path
    reverse = routing.all_shortest_paths(graph, path[-1], path[0])
    assert routing.fat_tree_ecmp(reverse, flow_hash) == path[::-1]


def test_ecmp_needs_a_path_between_hosts() -> None:
    with pytest.raises(ValueError, match="path"):
        routing.fat_tree_ecmp([], 1)
    router = rail.ECMP(rail.build(4, 2, 2, 2))
    with pytest.raises(ValueError, match="host"):
        router.routes(0, 0)
    with pytest.raises(ValueError, match="host"):
        router.routes(0, 6)


def test_days_rail_forward_and_feedback() -> None:
    # In ecmp_rail, only the forward path changes on the second message.
    router = rail.ECMP(rail.build(4, 2, 2, 2))
    assert router.routes(1, 2) == ([1, 7, 9, 6, 2], [2, 6, 8, 7, 1])
    assert router.routes(1, 2) == ([1, 7, 8, 6, 2], [2, 6, 8, 7, 1])
    assert router.routes(0, 2) == ([0, 6, 2], [2, 6, 0])


def test_days_rail_ports_follow_each_ordered_pair() -> None:
    # Days tests/rail_ecmp.rs GOLDEN, interleaving pairs and segments.
    graph = rail.build(1024, 8, 64, 64)
    router = rail.ECMP(graph)
    for src, dst, data, feedback in [
        (0, 9, 3950278924, 467874184),
        (0, 513, 578459856, 3960334553),
        (9, 0, 1494975977, 2496838089),
        (0, 9, 1755842688, 2259733376),
        (9, 0, 3196724668, 876198558),
        (0, 513, 3715120998, 1736930209),
        (0, 9, 1819865414, 2740804611),
        (0, 9, 3457782745, 693381149),
    ]:
        forward, reverse = router.routes(src, dst)
        # The PSWs occupy nodes 1168..1231 in descending routing order.
        assert forward[2] == 1231 - data % 64
        assert reverse[2] == 1231 - feedback % 64
        for path in (forward, reverse):
            assert nx.is_simple_path(graph, path)
        assert (forward[0], forward[-1]) == (reverse[-1], reverse[0]) == (src, dst)


def test_rail_source_ports_wrap_after_65536_messages() -> None:
    router = rail.ECMP(rail.build(128, 8, 64, 64))
    first = router.routes(0, 9)
    for _ in range(65535):
        router.routes(0, 9)
    assert router.routes(0, 9) == first
