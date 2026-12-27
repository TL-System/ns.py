"""Observe source ticks and the packet IDs they reserve on a shared host."""

import pytest
import simpy

from ns.host.host import Host
from ns.packet.constant import ConstantSource
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.utils.schedule import Origin, seconds


def test_ticks_do_not_drift_and_the_last_packet_is_full() -> None:
    env = simpy.Environment()
    host = Host(env, rate=8e9)
    source = ConstantSource(host, packet_size=10, interval=0.1, size=31)
    source.out = sink = PacketSink(env)
    env.run()
    assert sink.arrivals[0] == [0, 0.1, 0.2, 0.3]
    assert sink.packet_sizes[0] == [10] * 4
    assert (source.packets_sent, source.sent_size) == (4, 40)
    assert env.now == 0.3


def test_first_ids_in_flow_order_then_next_id_at_emission() -> None:
    env = simpy.Environment()
    host = Host(env, rate=8e9, origin=Origin(1), process_count=4)
    ConstantSource(host, 100, seconds(1), flow_id=0, size=100, initial_delay=seconds(5))
    ConstantSource(host, 100, seconds(5), flow_id=1, size=200)
    assert not host.senders  # Constant sources receive no feedback.
    packets: list[Packet] = []

    class Link:
        def put(self, packet: Packet) -> None:
            packets.append(packet)

    host.out = Link()
    env.run(until=seconds(1))
    # Both flows already have first IDs. Flow 1 reserved its second ID when
    # it sent at t=0, long before that packet can leave the card.
    assert host.next_packet_id() == 13
    env.run()
    assert [(p.packet_id, p.flow_id, p.time) for p in packets] == [
        (5, 1, 0),
        (1, 0, seconds(5)),
        (9, 1, seconds(5)),
    ]
    assert [p.uid for p in packets] == [5, 1, 9]
    assert host.next_packet_id() == 17


def test_exclusive_finish_does_not_reserve_another_id() -> None:
    env = simpy.Environment()
    host = Host(env, rate=8e9)
    source = ConstantSource(host, 64, 0.1, initial_delay=0.1, finish=0.3)
    source.out = sink = PacketSink(env)
    env.run()
    assert sink.arrivals[0] == [0.1, 0.2]
    assert host.next_packet_id() == 2
    assert env.now == 0.2


def test_flow_that_starts_after_the_finish_still_reserves_its_first_id() -> None:
    env = simpy.Environment()
    host = Host(env, rate=8e9)
    late = ConstantSource(host, 64, 1, initial_delay=9, finish=5, flow_id=0)
    source = ConstantSource(host, 64, 1, size=128, finish=5, flow_id=1)
    source.out = sink = PacketSink(env)
    env.run()
    assert (late.packets_sent, source.packets_sent) == (0, 2)
    assert sink.arrivals[1] == [0, 1]
    # The late flow took ID 0, the other one 1 and 2.
    assert host.next_packet_id() == 3
    assert env.now == 1


def test_empty_flow_never_reserves_a_packet() -> None:
    env = simpy.Environment()
    host = Host(env, rate=8e9)
    source = ConstantSource(host, 64, 1, size=0, initial_delay=1)
    env.run()
    assert source.packets_sent == 0
    assert host.next_packet_id() == 0
    assert env.now == 0


def test_rejects_a_zero_packet_or_an_interval_shorter_than_the_grid() -> None:
    host = Host(simpy.Environment(), rate=8e9)
    with pytest.raises(ValueError, match="packet_size"):
        ConstantSource(host, 0, 0.1, size=1)
    with pytest.raises(ValueError, match="interval"):
        ConstantSource(host, 1, 1e-10, size=1)
