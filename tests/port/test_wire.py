import simpy

from ns.packet.packet import Packet
from ns.port.port import Port
from ns.port.wire import Wire
from ns.utils.schedule import seconds


class CaptureSink:
    def __init__(self, env):
        self.env = env
        self.received = []

    def put(self, packet):
        self.received.append((self.env.now, packet))


def test_fixed_propagation_overlaps_and_adds_to_serialization():
    env = simpy.Environment()
    port = Port(env, rate=800)
    wire = Wire(env, lambda: 2)
    sink = CaptureSink(env)
    port.out = wire
    wire.out = sink
    packets = [Packet(0, 100, i) for i in range(3)]
    for packet in packets:
        port.put(packet)
    env.run()

    assert sink.received == [(3, packets[0]), (4, packets[1]), (5, packets[2])]
    assert wire.packets_rec == 3
    assert all(packet.time == 0 for packet in packets)


def test_variable_delay_preserves_wire_fifo_without_extra_serialization():
    env = simpy.Environment()
    delays = iter([5, 1, 0])
    wire = Wire(env, lambda: next(delays))
    sink = CaptureSink(env)
    wire.out = sink
    packets = [Packet(0, 100, i) for i in range(3)]
    for packet in packets:
        wire.put(packet)
    env.run()

    assert sink.received == [(5, packet) for packet in packets]


def test_entry_time_belongs_to_wire_when_packet_is_shared():
    env = simpy.Environment()
    delays = iter([10, 12])
    first_wire = Wire(env, lambda: next(delays))
    second_wire = Wire(env, lambda: 0)
    first_wire.out = CaptureSink(env)
    second_wire.out = CaptureSink(env)
    head = Packet(0, 100, 1)
    shared = Packet(0, 100, 2)
    first_wire.put(head)
    first_wire.put(shared)

    def second_path():
        yield env.timeout(3)
        second_wire.put(shared)

    env.process(second_path())
    env.run()

    assert first_wire.out.received == [(10, head), (12, shared)]
    assert second_wire.out.received == [(3, shared)]


def test_loss_schedule_drops_identity_and_does_not_block_following_packet(monkeypatch):
    env = simpy.Environment()
    observed_ids = []

    def loss(packet_id):
        observed_ids.append(packet_id)
        return 1 if packet_id == 2 else 0

    monkeypatch.setattr("ns.port.wire.random.uniform", lambda _a, _b: 0.5)
    wire = Wire(env, lambda: 1, loss_dist=loss)
    wire.out = CaptureSink(env)
    packets = [Packet(0, 100, i) for i in range(3)]
    for packet in packets:
        wire.put(packet)
    env.run()

    assert observed_ids == [0, 1, 2]
    assert wire.out.received == [(1, packets[0]), (1, packets[1])]
    assert wire.packets_rec == 3


def test_numeric_stop_excludes_delivery_at_boundary():
    env = simpy.Environment()
    wire = Wire(env, lambda: 1)
    wire.out = CaptureSink(env)
    packet = Packet(0, 100, 1)
    wire.put(packet)
    env.run(until=1)

    assert wire.out.received == []
    env.run()
    assert wire.out.received == [(1, packet)]


def test_only_a_positive_number_without_loss_or_debug_is_fixed() -> None:
    env = simpy.Environment()
    assert Wire(env, 5e-6).fixed_ns == 5000
    assert Wire(env, 1).fixed_ns == 1_000_000_000
    assert not Wire(env, 0.4e-9).fixed_ns
    assert not Wire(env, -1).fixed_ns
    assert not Wire(env, lambda: 5e-6).fixed_ns
    assert not Wire(env, 5e-6, loss_dist=lambda packet_id: 0).fixed_ns
    assert not Wire(env, 5e-6, debug=True).fixed_ns


def test_booked_packets_enter_the_wire_only_when_sending_finishes() -> None:
    env = simpy.Environment()
    wire = Wire(env, 4.6e-9)
    wire.out = sink = CaptureSink(env)
    first, second = Packet(0, 2, 1), Packet(0, 3, 2)
    wire.carry(first, 2)
    wire.carry(second, 5)

    # Neither entry needs an event. At 2 ns only the first packet has entered.
    assert env.peek() == seconds(7)
    assert wire.packets_rec == 0 and not wire.store.items
    env.run(until=seconds(2))
    assert wire.packets_rec == 1 and wire.store.items == [first]
    assert first.current_time == seconds(2)
    env.run(until=seconds(5))
    assert wire.packets_rec == 2 and wire.store.items == [first, second]
    assert second.current_time == seconds(5)
    env.run(until=seconds(8))
    assert wire.packets_rec == 2 and wire.store.items == [second]
    env.run()
    assert wire.packets_rec == 2 and not wire.store.items
    assert sink.received == [(seconds(7), first), (seconds(10), second)]


def test_numeric_delay_tests_loss_at_entry_and_counts_drops() -> None:
    env = simpy.Environment(initial_time=seconds(1))
    wire = Wire(env, seconds(3), loss_dist=lambda packet_id: float(packet_id == 1))
    wire.out = sink = CaptureSink(env)
    first, second = Packet(0, 1, 1), Packet(0, 1, 2)
    assert wire.put(first) is None
    accepted = wire.put(second)
    assert accepted is not None and accepted.processed
    assert first.current_time == second.current_time == seconds(1)
    assert wire.packets_rec == 2 and wire.store.items == [second]
    env.run()
    assert sink.received == [(seconds(4), second)]
    assert wire.packets_rec == 2 and not wire.store.items


def test_loss_can_depend_on_the_count_that_includes_this_packet() -> None:
    env = simpy.Environment()
    wire = Wire(env, 1, loss_dist=lambda packet_id: float(wire.packets_rec % 3 == 0))
    wire.out = sink = CaptureSink(env)
    for packet_id in range(1, 8):
        wire.put(Packet(0, 1, packet_id))
    env.run()
    assert [packet.packet_id for _, packet in sink.received] == [1, 2, 4, 5, 7]


def test_the_counter_can_start_again_while_a_packet_is_booked() -> None:
    env = simpy.Environment()
    wire = Wire(env, 1)
    wire.out = CaptureSink(env)
    wire.put(Packet(0, 1, 1))
    wire.carry(Packet(0, 1, 2), 5)
    wire.packets_rec = 0
    assert wire.packets_rec == 0
    env.run()
    assert wire.packets_rec == 1
