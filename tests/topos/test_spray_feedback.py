"""Which entropy values return to a sender, and when it can use them again."""

import pytest
import simpy

from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.dcqcn_source import DCQCNSink
from ns.packet.packet import Packet
from ns.packet.roce_generator import SelectiveRoCE
from ns.packet.roce_sink import SelectiveRoCESink
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.topos import fattree, rail
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths
from ns.utils.recorder import Tap
from ns.utils.schedule import seconds


@pytest.mark.parametrize("transport", ["tcp", "selective"])
def test_reply_echoes_the_triggering_value_even_on_a_duplicate(transport: str) -> None:
    env = simpy.Environment()
    host = Host(env, 8e9)
    if transport == "tcp":
        sink = TCPSink(env, host=host)
    else:
        sink = SelectiveRoCESink(env, host=host, size=1000, mtu=1000)
    replies: list[Packet] = []
    sink.out = Tap(replies.append)

    # Two attempts at the same byte offset and on the same path can have
    # different entropy values. The second arrival carries the mark.
    for value in (2, 0):
        packet = Packet(0, 1000, 0)
        packet.spray_index = 1
        packet.spray_value = value
        packet.ect = True
        packet.ce = value == 0
        sink.put(packet)

    assert [reply.spray_value for reply in replies] == [2, 0]
    assert [reply.ece for reply in replies] == [False, True]
    assert [reply.spray_index for reply in replies] == [None, None]


def test_cnp_echoes_only_the_mark_that_earned_a_notification() -> None:
    env = simpy.Environment()
    sink = DCQCNSink(env, host=Host(env, 8e9), cnp_interval=1e-6)
    replies: list[Packet] = []
    sink.out = Tap(replies.append)

    # A second mark in the same microsecond earns no CNP. The next one,
    # exactly at the deadline, carries its own value.
    for value in (3, 2, 1):
        if value == 1:
            env.run(until=1e-6)
        packet = Packet(env.now, 1000, value)
        packet.ce = True
        packet.spray_value = value
        sink.put(packet)

    assert [reply.spray_value for reply in replies] == [3, 1]


def test_feedback_matches_days_when_every_dctcp_packet_is_marked() -> None:
    env = simpy.Environment()
    graph = fattree.build(4)
    graph.remove_nodes_from(range(21, 36, 2))
    ramp = ECNRamp(1000, 1000, 1, 64000)
    net = Network(env, graph, rate=8e9, delay=100e-9, ecn=ramp)
    net.spray(
        0,
        all_shortest_paths(graph, 20, 32),
        mode="feedback",
        seed=7,
        flow_key=17913354264197827148,
        entropy_count=3,
        hold=16e-6,
        saturated_pct=100,
    )
    src, dst = net.hosts[20], net.hosts[32]
    dst.receivers[0] = sink = TCPSink(env, host=dst)
    tcp = TCPPacketGenerator(env, Flow(0, 20, 32, size=12000), DCTCP(mss=1000), host=src)

    # Record choices as soon as each segment joins the transmit queue.
    values: list[int | None] = []

    def enqueue(packet: Packet) -> None:
        src.tx.put(packet)
        values.append(packet.spray_value)

    tcp.out = Tap(enqueue)
    env.run()

    # Days uses 14 positions for 12 sends. Values 1 and 2 share core 1
    # but have independent holds. All twelve ACKs return through core 0.
    assert values == [0, 1, 2, 2, 1, 0, 0, 2, 1, 1, 0, 2]
    assert [net.switches[i].demux.packets_received for i in range(4)] == [12, 8, 4, 0]
    assert sink.arrivals[0][-1] == seconds(82000)
    assert tcp.last_ack == 12000


def test_selective_roce_skips_within_the_same_round_even_when_it_wraps() -> None:
    env = simpy.Environment()
    graph = rail.build(4, 2, 2, 2)
    net = Network(env, graph, rate=8e9, ecn=ECNRamp(2000, 2000, 1, 64000))
    paths = all_shortest_paths(graph, 1, 2)
    net.spray(1, paths, mode="feedback", entropy_count=3, hold=100e-6, saturated_pct=100)

    # Only value 1 leads to spine 9. Its marked ACK returns before the
    # next frame is built, even without a DCQCN controller on this flow.
    port = net.ports[7, 9]
    assert isinstance(port, FIFOServer)
    port.ecn = ECNRamp(1000, 1000, 1, 64000)
    sink = SelectiveRoCESink(env, host=net.hosts[2], size=7000, mtu=1000)
    sender = SelectiveRoCE(
        env, Flow(1, 1, 2, size=7000), host=net.hosts[1], sink=sink, rate=1e9, rto=20e-6
    )
    frames: list[Packet] = []
    sender.on_frame = frames.append
    env.run()

    # The rounds are [0, 1, 2], [0, 2, 1], [2, 1, 0]. The sixth send
    # wraps to 0 in round two. It consumes two positions, so the next
    # send starts at 1 in round three and skips to 0 again.
    assert [frame.spray_value for frame in frames] == [0, 1, 2, 0, 2, 0, 0]
    assert sender.snd_una == sink.bytes_delivered == 7000


@pytest.mark.parametrize(
    "at_ns, renew, saturated_pct, expected",
    [(159, False, 51, 0), (160, False, 51, 1), (160, True, 51, 0), (159, False, 50, 1)],
)
def test_hold_expires_at_its_deadline_unless_renewed_or_ignored_at_saturation(
    at_ns: int, renew: bool, saturated_pct: int, expected: int
) -> None:
    env = simpy.Environment()
    graph = rail.build(4, 2, 2, 2)
    net = Network(env, graph, rate=8e9)
    paths = all_shortest_paths(graph, 1, 2)
    net.spray(
        7,
        paths,
        mode="feedback",
        seed=3,
        entropy_count=2,
        hold=seconds(100),
        saturated_pct=saturated_pct,
    )
    src, dst = net.hosts[1], net.hosts[2]
    src.senders[7] = PacketSink(env)
    dst.receivers[7] = PacketSink(env)

    # The first two sends use 0 and 1. The next round would start at 1.
    for i in range(2):
        src.tx.put(Packet(0, 10, i, flow_id=7))

    # The first CNP holds 1 through 159 ns. At 50% saturation the one
    # hold is ignored, at 51% it still matters.
    for when in [60, 90] if renew else [60]:
        env.run(until=seconds(when))
        reply = Packet(env.now, 64, 1, flow_id=7)
        reply.kind = "dcqcn_cnp"
        reply.spray_value = 1
        src.put(reply)

    env.run(until=seconds(at_ns))
    data = Packet(env.now, 10, 2, flow_id=7)
    src.tx.put(data)
    env.run()
    assert data.spray_value == data.spray_index == expected


@pytest.mark.parametrize(
    "hold, percent",
    [(None, 50), (0, 50), (0.4e-9, 50), (1e-6, None), (1e-6, 0), (1e-6, 101)],
)
def test_feedback_requires_a_positive_hold_and_saturation_percentage(
    hold: float | None, percent: int | None
) -> None:
    graph = rail.build(4, 2, 2, 2)
    net = Network(simpy.Environment(), graph, rate=8e9)
    paths = all_shortest_paths(graph, 1, 2)
    with pytest.raises(ValueError, match="hold|saturated_pct"):
        net.spray(0, paths, mode="feedback", entropy_count=2, hold=hold, saturated_pct=percent)
    with pytest.raises(ValueError, match="feedback"):
        net.spray(0, paths, mode="ecmp", entropy_count=2, hold=1e-6)
    net.route(0, paths[0])
