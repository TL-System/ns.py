"""By default, a reply retraces the path of the sprayed packet it answers.

Switch and host numbers below are their positions in Network's two tables.
A fat tree has two aggregation switches per pod and four cores. The two
leaves of the rail fabric share four spines.
"""

from itertools import pairwise

import networkx as nx
import pytest
import simpy

from ns.host.host import Host
from ns.packet.dcqcn_source import DCQCNSink
from ns.packet.packet import Packet
from ns.packet.roce_sink import RoCESink, SelectiveRoCESink
from ns.packet.tcp_sack import SackSink
from ns.packet.tcp_sink import TCPSink
from ns.topos import fattree, rail
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, entropy_paths, spray_flow_key
from ns.utils.recorder import Tap
from ns.utils.schedule import seconds

TREE = fattree.build(4)
RAIL = rail.build(4, 2, 2, 4)
TREE_BACK = [[5, 12, 16, 8, 0], [5, 12, 17, 8, 0], [5, 13, 18, 9, 0], [5, 13, 19, 9, 0]]
RAIL_BACK = [[1, spine, 0] for spine in range(2, 6)]


def test_direct_link_needs_no_switch_for_the_return() -> None:
    graph = nx.Graph()
    graph.add_nodes_from([0, 1], type="host")
    graph.add_edge(0, 1)
    env = simpy.Environment()
    net = Network(env, graph, rate=8e9)
    sender, receiver, _ = install(net, "ecmp", 0, 1)
    replies: list[Packet] = []
    sender.senders[1] = Tap(replies.append)
    receiver.receivers[1] = TCPSink(env, host=receiver)
    sender.tx.put(Packet(0, 100, 0, flow_id=1))
    env.run()
    assert [p.ack for p in replies] == [100]


def install(
    net: Network, mode: str, src: int, dst: int, fid: int = 1
) -> tuple[Host, Host, list[list[int]]]:
    names = list(net.hosts)
    a, b = names[src], names[dst]
    assert isinstance(a, int) and isinstance(b, int)
    paths = all_shortest_paths(net.graph, a, b)
    net.spray(
        fid,
        paths,
        mode=mode,
        seed=7,
        flow_key=spray_flow_key(7, fid, src, dst),
        entropy_count=8 if mode in ("ecmp", "feedback") else None,
        hold=seconds(1000) if mode == "feedback" else None,
        saturated_pct=50 if mode == "feedback" else None,
    )
    return net.hosts[a], net.hosts[b], paths


def check_path(net: Network, packet: Packet, path: list[int]) -> None:
    """Check each output port used on the wire, including the last one to the host."""
    assert list(packet.perhop_time) == [
        f"{u}_{net.port_numbers[u, v]}" for u, v in pairwise(path[1:])
    ]


@pytest.mark.parametrize(
    "graph,dst,mode,held,ranks",
    [
        # 1 and 4–8. Path 3 goes out through 9, 19, 13 and back through 13, 19, 9.
        (TREE, 5, "random", [], [0, 3, 1, 2]),
        (TREE, 5, "permute", [], [2, 3, 0, 1]),
        (TREE, 5, "ecmp", [], [2, 3, 1, 1]),
        (TREE, 5, "feedback", [], [2, 3, 1, 1]),
        (TREE, 5, "feedback", [6], [3]),
        # 2 and 9–12. Path 2 goes through spine 4 in both directions.
        (RAIL, 1, "random", [], [2, 0, 0, 2]),
        (RAIL, 1, "permute", [], [2, 3, 0, 1]),
        (RAIL, 1, "ecmp", [], [3, 3, 3, 1]),
        (RAIL, 1, "feedback", [], [3, 3, 3, 1]),
        (RAIL, 1, "feedback", [2, 3, 4], [1]),
    ],
)
def test_the_first_replies(
    graph: nx.Graph, dst: int, mode: str, held: list[int], ranks: list[int]
) -> None:
    env = simpy.Environment()
    net = Network(env, graph, rate=8e9)
    src, receiver, paths = install(net, mode, 0, dst)
    replies: list[Packet] = []
    src.senders[1] = Tap(replies.append)
    receiver.receivers[1] = TCPSink(env, host=receiver)
    for value in held:
        src.spray_feedback[1].penalize(value, 0)

    env.run(until=seconds(500))
    data = [Packet(env.now, 100, 100 * i, flow_id=1) for i in range(len(ranks))]
    for packet in data:
        src.tx.put(packet)
    env.run()

    back = TREE_BACK if graph is TREE else RAIL_BACK
    names = list(net.switches)
    for packet, reply, rank in zip(data, replies, ranks, strict=True):
        path = paths[rank]
        assert packet.spray_index == reply.spray_index == rank
        assert [names.index(u) for u in path[-2:0:-1]] == back[rank]
        check_path(net, packet, path)
        check_path(net, reply, path[::-1])

    if mode in ("ecmp", "feedback"):
        values = [6, 7, 0, 1] if graph is TREE else [2, 3, 4, 5]
        assert [p.spray_value for p in replies] == [v for v in values if v not in held][
            : len(ranks)
        ]

    # 17 and 18. In one permutation we see every candidate in both directions.
    # Each path includes the sending host's link and the switches' outputs.
    if mode == "permute":
        assert {p.spray_index for p in replies} == {0, 1, 2, 3}
        forward = sum(1 + len(p.perhop_time) for p in data)
        reverse = sum(1 + len(p.perhop_time) for p in replies)
        assert forward == (24 if graph is TREE else 16)
        assert forward + reverse == (48 if graph is TREE else 32)


@pytest.mark.parametrize(
    "graph,step,dst,mode,j,ranks",
    [
        (TREE, 8, 5, "permute", 0, (2, 0)),
        (RAIL, 2, 1, "random", 0, (2, 0)),
        (TREE, 8, 5, "ecmp", 2, (1, 2)),
        (RAIL, 2, 1, "ecmp", 2, (3, 2)),
    ],
)
def test_two_flows_between_the_same_switches(
    graph: nx.Graph, step: int, dst: int, mode: str, j: int, ranks: tuple[int, int]
) -> None:
    """13 and 14. Their first or third packets come back by different paths."""
    env = simpy.Environment()
    net = Network(env, graph, rate=8e9)
    received = []
    for fid, src in ((1, 0), (2, step)):
        sender, receiver, paths = install(net, mode, src, src + dst, fid)
        replies: list[Packet] = []
        sender.senders[fid] = Tap(replies.append)
        receiver.receivers[fid] = TCPSink(env, host=receiver)
        for i in range(j + 1):
            sender.tx.put(Packet(0, 100, 100 * i, flow_id=fid))
        received.append((replies, paths))
    env.run()
    for (replies, paths), rank in zip(received, ranks, strict=True):
        # The ACK of the third packet can overtake the second one.
        (reply,) = [p for p in replies if p.packet_id == 100 * j]
        check_path(net, reply, paths[rank][::-1])


@pytest.mark.parametrize("graph,dst", [(TREE, 5), (RAIL, 1)])
@pytest.mark.parametrize("mode", ["random", "permute", "ecmp", "feedback"])
def test_all_choices(graph: nx.Graph, dst: int, mode: str) -> None:
    """3. A choice is a path number or an entropy value, depending on the mode."""
    env = simpy.Environment()
    net = Network(env, graph, rate=8e9)
    src, receiver, paths = install(net, mode, 0, dst)
    src.senders[1] = Tap(lambda packet: None)
    rank = entropy_paths(paths, net.switches, spray_flow_key(7, 1, 0, dst), 7)

    entropy = mode in ("ecmp", "feedback")
    for value in range(8 if entropy else 4):
        index = rank(value) if entropy else value
        reply = Packet(env.now, 64, 0, flow_id=1)
        reply.ack = 0
        reply.spray_index = index
        receiver.tx.put(reply)
        env.run()
        check_path(net, reply, paths[index][::-1])


@pytest.mark.parametrize("graph,dst", [(TREE, 5), (RAIL, 1)])
@pytest.mark.parametrize("mode", ["random", "permute"])
def test_an_invalid_path_has_no_way_back(graph: nx.Graph, dst: int, mode: str) -> None:
    """16. Four paths, numbered 0 to 3. Even 4 has no reverse route."""
    net = Network(simpy.Environment(), graph, rate=8e9)
    _, _, paths = install(net, mode, 0, dst)
    leaf = net.switches[paths[0][-2]]
    for index in range(4, 8):
        reply = Packet(0, 64, 0, flow_id=1)
        reply.ack = 0
        reply.spray_index = index
        with pytest.raises(ValueError, match="No route"):
            leaf.put(reply)


@pytest.mark.parametrize(
    "graph,src,dst,mode,choice,expected",
    [
        (TREE, 0, 1, "permute", 1, [1, 9, 0]),
        (TREE, 0, 8, "permute", 0, [0]),
        (RAIL, 1, 3, "ecmp", 6, [1]),
    ],
)
def test_short_paths(
    graph: nx.Graph, src: int, dst: int, mode: str, choice: int, expected: list[int]
) -> None:
    """15. Two ways up within one pod, no choice at all under one switch."""
    env = simpy.Environment()
    net = Network(env, graph, rate=8e9)
    sender, receiver, paths = install(net, mode, src, dst)
    sender.senders[1] = Tap(lambda packet: None)
    reply = Packet(0, 64, 0, flow_id=1)
    reply.ack = 0
    if mode == "ecmp":
        rank = entropy_paths(paths, net.switches, spray_flow_key(7, 1, 0, 1), 7)
        reply.spray_index = rank(choice)
    else:
        reply.spray_index = choice
    receiver.tx.put(reply)
    env.run()
    path = paths[reply.spray_index][::-1]
    assert [list(net.switches).index(u) for u in path[1:-1]] == expected
    check_path(net, reply, path)


@pytest.mark.parametrize("transport", ["tcp", "sack", "selective", "roce", "dcqcn"])
def test_each_copy_earns_its_own_return_path(transport: str) -> None:
    env = simpy.Environment()
    net = Network(env, RAIL, rate=8e9)
    src, dst, paths = install(net, "permute", 0, 1)
    replies: list[Packet] = []
    src.senders[1] = Tap(replies.append)
    if transport == "selective":
        dst.receivers[1] = SelectiveRoCESink(env, host=dst, size=1000, mtu=1000)
    elif transport == "roce":
        dst.receivers[1] = RoCESink(env, host=dst, size=1000)
    elif transport == "dcqcn":
        dst.receivers[1] = DCQCNSink(env, host=dst)
    else:
        dst.receivers[1] = (SackSink if transport == "sack" else TCPSink)(env, host=dst)

    # The first selective frame earns a NACK. Its repeat earns an ACK.
    for repeat in (False, True):
        packet = Packet(0, 1000, 0, flow_id=1)
        packet.trimmed = int(transport == "selective" and not repeat)
        packet.retransmission = repeat
        packet.ce = True
        src.tx.put(packet)
    env.run()
    if transport == "selective":
        assert [p.kind for p in replies] == ["roce_selective_nack", "roce_selective_ack"]
    for reply, rank in zip(replies, (2, 3), strict=True):
        check_path(net, reply, paths[rank][::-1])
