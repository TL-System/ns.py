"""Rank-local progress over ordinary host links."""

from collections.abc import Generator
from typing import cast

import networkx as nx
import pytest
import simpy

from ns.collectives import Message, ring_all_reduce, ring_broadcast, send_recv
from ns.collectives.runner import Collective
from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.scheduler.base import Scheduler
from ns.scheduler.fifo import FIFOServer
from ns.topos.network import Network
from ns.utils.recorder import Tap
from ns.utils.schedule import seconds


def network(env: simpy.Environment) -> Network:
    graph = nx.star_graph(["switch", "a", "b", "c"])
    graph.add_node("switch", type="switch")
    graph.add_nodes_from("abc", type="host")
    # At 8 Gb/s a link takes one ns per byte, plus ten ns propagation.
    return Network(env, graph, rate=8e9, delay=seconds(10))


def test_last_ack_and_last_byte_release_different_successors() -> None:
    env = simpy.Environment()
    messages = [
        Message(0, 0, 1, 100, ()),
        Message(1, 1, 2, 50, (0,)),
        Message(2, 0, 2, 50, (0,)),
    ]
    run = Collective(network(env), messages, ["a", "b", "c"])
    env.run(until=seconds(320))
    assert run.received[0].value == seconds(220)
    assert not run.acked[0].triggered
    with pytest.raises(RuntimeError, match="unfinished"):
        _ = run.completion_time
    env.run(until=run.done)
    assert run.acked[0].value == seconds(320)
    # b forwards behind its own ACK. a must wait for that ACK to arrive.
    assert run.received[1].value == seconds(380)
    assert run.received[2].value == seconds(440)
    assert env.now == run.completion_time == seconds(540)


class CountingSender:
    """A user's own sender: it wraps the real one and counts the ACKs."""

    def __init__(self, sender: TCPPacketGenerator) -> None:
        self.sender = sender
        self.acks = 0

    def put(self, ack: Packet) -> None:
        self.acks += 1
        self.sender.put(ack)


def test_a_sender_of_another_class_starts_by_itself() -> None:
    env = simpy.Environment()
    senders = []

    def pair(flow: Flow, src: Host, dst: Host) -> tuple[TCPPacketGenerator, TCPSink]:
        cc = TCPReno(mss=1000, cwnd=2000)
        sender = CountingSender(TCPPacketGenerator(env, flow, cc, host=src))
        senders.append(sender)
        return cast(TCPPacketGenerator, sender), TCPSink(env, host=dst)

    # The second message waits for the first one. Each is two segments.
    run = Collective(network(env), ring_broadcast(3, 1500), ["a", "b", "c"], tcp=pair)
    env.run()
    assert run.done.processed
    assert [sender.acks for sender in senders] == [2, 2]


def test_concurrent_and_sequential_calls() -> None:
    env = simpy.Environment()
    net = network(env)
    first = Collective(net, send_recv(2, 300), ["a", "b"])
    second = Collective(net, send_recv(2, 100), ["a", "c"], first_flow=1)

    def next_round() -> Generator[simpy.Event]:
        """Insert an ordinary compute delay after both transfers."""
        yield first.done & second.done
        yield env.timeout(seconds(100))
        third = Collective(net, send_recv(2, 20), ["c", "a"], first_flow=2)
        yield third.done
        assert third.completion_time == seconds(980)

    env.process(next_round())
    env.run()
    assert first.completion_time == seconds(720)
    assert second.completion_time == seconds(620)
    assert set(net.hosts["a"].senders) == {0, 1}
    assert net.hosts["a"].senders[0].last_ack == 300
    assert net.hosts["b"].receivers[0].bytes_delivered == 300


def test_equal_length_routes_follow_days() -> None:
    env = simpy.Environment()
    graph = nx.Graph()
    graph.add_nodes_from([0, 1], type="host")
    graph.add_nodes_from([2, 3, 4, 5], type="switch")
    # The graph lists 3 first, but Days visits the largest switch ID first.
    graph.add_edges_from([(0, 2), (1, 5), (2, 3), (3, 5), (2, 4), (4, 5)])
    net = Network(env, graph, rate=8e9)
    via_three = net.wires[2, 3]
    via_four = net.wires[2, 4]

    run = Collective(net, send_recv(2, 100), [0, 1])
    env.run(until=run.done)

    assert via_three.packets_rec == 0
    assert via_four.packets_rec == 1


def data_ids(net: Network, host: str) -> list[int]:
    """Record the packet IDs the card hands to its wire, excluding ACKs."""
    ids: list[int] = []
    wire = net.wires[host, "switch"]

    def observe(packet: Packet) -> None:
        if packet.ack is None:
            assert packet.uid is not None
            ids.append(packet.uid)
        wire.put(packet)

    net.hosts[host].out = Tap(observe)
    return ids


@pytest.mark.parametrize("cause", ["initial", "compute", "received"])
def test_simultaneous_sends_number_their_first_windows_in_order(cause: str) -> None:
    env = simpy.Environment()
    net = network(env)
    ids = data_ids(net, "b")
    messages = []
    if cause == "received":
        messages.append(Message(0, 0, 1, 100, ()))
    waits = (0,) if messages else ()
    for dst in (0, 2):
        messages.append(Message(len(messages), 1, dst, 1501, waits))
    compute = seconds(17) if cause == "compute" else 0
    run = Collective(net, messages, list("abc"), compute=compute)
    env.run(until=run.done)
    # Host b gets IDs 1, 7, 13, ... Initial senders reserve one ID apiece.
    # After a timer or receipt releases them, each window opens in full.
    assert ids == ([1, 13, 7, 19] if cause == "initial" else [7, 13, 19, 25])


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_initial_packet_precedes_compute_timer_ids(order: tuple[int, int]) -> None:
    env = simpy.Environment()
    net = network(env)
    ids = data_ids(net, "a")
    for fid in order:
        Collective(
            net,
            send_recv(2, 100),
            ["a", "b"],
            first_flow=fid,
            compute=seconds(fid),
        )
    env.run()
    # Only the first flow is ready. The second host-local ID (6) is a timer.
    assert ids == [0, 12]


@pytest.mark.parametrize("priority", [None, 0])
def test_roce_broadcast_starts_when_data_arrives(priority: int | None) -> None:
    env = simpy.Environment()

    def pair(flow: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, RoCESink]:
        sink = RoCESink(env, host=dst, size=100, ack_every_packets=2)
        sender = RoCEPacketGenerator(
            env,
            flow,
            host=src,
            mtu=60,
            rto=1e-6,
            sink=sink,
            priority=priority,
        )
        return sender, sink

    run = Collective(network(env), ring_broadcast(3, 100), list("abc"), roce=pair)
    env.run()
    # b emits a 64-byte ACK before forwarding two frames of its own.
    assert [event.value for event in run.received] == [seconds(180), seconds(424)]
    assert [event.value for event in run.acked] == [seconds(328), seconds(572)]
    assert run.completion_time == seconds(572)


def test_a_lost_segment_delays_forwarding_until_the_hole_is_filled() -> None:
    env = simpy.Environment()
    net = network(env)
    wire = net.wires["a", "switch"]
    downstream = net.wires["switch", "c"]

    def lose_first(packet_id: int) -> float:
        wire.loss_dist = None
        return 1

    wire.loss_dist = lose_first
    run = Collective(net, ring_broadcast(3, 1500), list("abc"))
    env.run(until=1)
    # The last segment reached b, but it cannot forward past missing byte 0.
    assert not run.received[0].triggered
    assert downstream.packets_rec == 0
    env.run()
    assert run.received[0].value == seconds(1_000_002_020)
    assert run.done.triggered


def test_zero_downstream_buffer_keeps_data_until_the_last_stage() -> None:
    env = simpy.Environment()
    graph = nx.path_graph(3)
    graph.add_nodes_from([0, 2], type="host")
    graph.add_node(1, type="switch")
    net = Network(env, graph, rate=8e9, server="DRR", weights=[1], buffer_size=2)
    port = net.ports[1, 2]
    assert isinstance(port, Scheduler)
    buffer = net.switches[1].egress_ports[net.port_numbers[1, 2]]
    stage = FIFOServer(env, 1e9, zero_buffer=True)
    port.zero_downstream_buffer = True
    port.out, stage.out = stage, net.wires[1, 2]
    run = Collective(net, send_recv(2, 1500), [0, 2])
    env.run(until=seconds(4000))
    assert (buffer.packet_count, buffer.byte_size) == (2, 1500)
    env.run()
    assert buffer.packet_count == buffer.byte_size == buffer.packets_dropped == 0
    assert run.completion_time == seconds(14_080)


def test_empty_schedule_completes_immediately() -> None:
    env = simpy.Environment(initial_time=1)
    run = Collective(network(env), ring_all_reduce(1, 100), ["b"])
    env.run(until=run.done)
    assert run.completion_time == env.now == 1


def test_empty_schedule_still_waits_for_its_compute_step() -> None:
    env = simpy.Environment()
    run = Collective(network(env), [], ["c"], compute=seconds(13))
    env.run(until=run.done)
    assert run.completion_time == env.now == seconds(13)


def test_too_few_hosts() -> None:
    with pytest.raises(ValueError, match="host"):
        Collective(network(simpy.Environment()), ring_all_reduce(3, 30), ["b", "c"])


def test_unknown_host() -> None:
    with pytest.raises(ValueError, match="host"):
        Collective(network(simpy.Environment()), send_recv(2, 10), ["a", "missing"])


@pytest.mark.parametrize("message", [Message(1, 0, 1, 10, ()), Message(0, 0, 1, 10, (-1,))])
def test_message_ids_index_the_schedule(message: Message) -> None:
    with pytest.raises(ValueError, match="IDs"):
        Collective(network(simpy.Environment()), [message], ["a", "b"])


def test_a_rank_cannot_wait_for_a_message_between_two_others() -> None:
    messages = [Message(0, 1, 2, 100, ()), Message(1, 0, 1, 100, (0,))]
    with pytest.raises(ValueError, match="Message 1 waits for one its rank never"):
        Collective(network(simpy.Environment()), messages, ["a", "b", "c"])


@pytest.mark.parametrize("length", [1, 2])
def test_cyclic_wait(length: int) -> None:
    messages = [Message(i, 0, 1, 100, ((i + 1) % length,)) for i in range(length)]
    with pytest.raises(ValueError, match="cycle"):
        Collective(network(simpy.Environment()), messages, ["a", "b"])
