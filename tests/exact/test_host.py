"""A host's senders and receivers share one transmitter."""

import pytest
import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.port.wire import Wire
from ns.utils.schedule import TIMER, Origin, call_at, seconds, to_ns
from scripts.benchmark import CountingEnvironment


class Capture:
    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.rows: list[tuple[int, int]] = []

    def put(self, packet: Packet) -> None:
        self.rows.append((to_ns(self.env.now), packet.packet_id))


def test_service_sees_same_instant_timers_and_orders_by_flow_then_id() -> None:
    env = simpy.Environment()
    host = Host(env, rate=3_000_000_000)
    host.out = link = Capture(env)
    first = Packet(0, 1, 0, flow_id=5)
    second = Packet(0, 1, 1, flow_id=3)
    third = Packet(0, 1, 2, flow_id=3)
    for packet in (first, second, third):
        packet.uid = host.next_packet_id()
    host.tx.put(first)
    host.tx.put(third)
    call_at(env, 0, host.tx.put, second, TIMER)
    # A later retry echoes an old timestamp. Its queue time is still 3 ns.
    call_at(env, 3, host.tx.put, Packet(0, 1, 3, flow_id=1))
    env.run()
    # An 8-bit packet at 3 Gbit/s rounds up to 3 ns on every transmission.
    assert link.rows == [(3, 1), (6, 2), (9, 0), (12, 3)]
    assert host.next_packet_id() == 4


def test_queue_uses_transmission_order_even_for_repeated_byte_offsets() -> None:
    env = simpy.Environment()
    host = Host(env, rate=8e9)
    host.out = link = Capture(env)
    packets = [Packet(0, 1, seq) for seq in (100, 0, 0)]
    for packet in packets:
        assert packet.uid is None
        host.tx.put(packet)
    assert [p.uid for p in packets] == [0, 1, 2]
    env.run()
    assert link.rows == [(1, 100), (2, 0), (3, 0)]


def test_arriving_data_and_feedback_use_the_same_host_link_and_ids() -> None:
    env = simpy.Environment()
    host = Host(env, rate=8e9, origin=Origin(2), process_count=5)
    host.out = link = Capture(env)

    class Reply:
        def __init__(self, size: int) -> None:
            self.size = size

        def put(self, packet: Packet) -> None:
            reply = Packet(env.now, self.size, host.next_packet_id(), flow_id=packet.flow_id)
            reply.uid = reply.packet_id
            host.tx.put(reply)

    host.senders[0] = Reply(100)
    host.receivers[1] = Reply(40)
    host.put(Packet(0, 100, 23, flow_id=1))
    host.put(Packet(0, 40, 4, flow_id=0))
    call_at(env, 200, host.put, Packet(seconds(200), 100, 31, flow_id=1))
    env.run()
    assert link.rows == [(100, 7), (140, 2), (240, 12)]


def test_host_departures_carry_the_senders_origin() -> None:
    env = simpy.Environment()
    link = Capture(env)
    for number in (1, 0):
        host = Host(env, rate=8e9, origin=Origin(number), process_count=2)
        host.out = link
        packet = Packet(0, 1 + number, host.next_packet_id())
        packet.uid = packet.packet_id
        call_at(env, 1 - number, host.tx.put, packet)
    env.run()
    assert link.rows == [(2, 0), (2, 1)]


def test_host_requires_a_positive_rate_and_a_valid_process_number() -> None:
    env = simpy.Environment()
    with pytest.raises(ValueError, match="rate"):
        Host(env, rate=0)
    with pytest.raises(ValueError, match="process"):
        Host(env, rate=8e9, origin=Origin(3), process_count=3)


def test_a_host_books_at_service_start_on_its_fixed_wire() -> None:
    env = CountingEnvironment()
    host = Host(env, rate=8e9)
    host.out = wire = Wire(env, seconds(500), origin=host.origin)
    wire.out = link = Capture(env)
    packets = [Packet(0, 100, i, flow_id=0) for i in range(3)]
    for packet in packets:
        host.tx.put(packet)
    env.step()
    assert host.packets_sent == 1 and wire.packets_rec == 0
    assert not wire.store.items
    env.run()

    # A byte takes 1 ns. The delay overlaps with sending the next packet.
    assert [time for time, *_ in link.rows] == [600, 700, 800]
    assert [to_ns(packet.current_time) for packet in packets] == [100, 200, 300]
    assert host.packets_sent == 3
    assert wire.packets_rec == 3 and not wire.store.items
    assert env.steps == 7  # A decision and an arrival per packet, and the end of the run.


def test_a_host_does_not_bypass_wire_subclasses() -> None:
    env = simpy.Environment()
    host = Host(env, rate=8e9)
    entries: list[float] = []

    class ObservedWire(Wire):
        def put(self, packet: Packet) -> simpy.Event | None:
            entries.append(env.now)
            return super().put(packet)

    host.out = wire = ObservedWire(env, seconds(5), origin=host.origin)
    wire.out = sink = Capture(env)
    host.tx.put(Packet(0, 2, 1))
    env.run()
    assert entries == [seconds(2)]
    assert sink.rows == [(7, 1)]
