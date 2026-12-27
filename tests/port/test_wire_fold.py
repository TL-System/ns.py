"""A port can book the far end of a fixed wire without changing packet service."""

from random import Random

import pytest
import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.monitor import PortMonitor
from ns.port.port import Port
from ns.port.red_port import REDPort
from ns.port.wire import Wire
from ns.scheduler.base import Scheduler
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.sp import SPServer
from ns.switch.fair import FairPacketSwitch
from ns.switch.switch import SimplePacketSwitch
from ns.utils.recorder import Recorder
from ns.utils.schedule import Origin, call_at, seconds


def test_one_arrival_per_hop_and_occupancy_during_propagation() -> None:
    env = simpy.Environment()
    port = Port(env, 8e9, qlimit=3, limit_bytes=True, element_id="port")
    arrivals: list[tuple[float, Packet, float]] = []

    class Sink:
        def put(self, packet: Packet) -> None:
            arrivals.append((env.now, packet, packet.current_time))

    port.out = wire = Wire(env, seconds(10), origin=port.origin)
    wire.out = Sink()
    # At 8 Gbit/s each byte takes one nanosecond to transmit.
    first, second = Packet(0, 1, 1), Packet(0, 2, 2)
    port.put(first)
    port.put(second)
    assert env.peek() == seconds(11)
    env.run(until=seconds(2))
    assert port.packet_count == 1 and port.byte_size == 2
    assert isinstance(port.byte_size, float)
    assert port.busy == 1 and port.busy_packet_size == 2
    assert port.store.items == [second]
    assert wire.store.items == [first] and wire.packets_rec == 1
    env.run(until=seconds(3))
    assert port.put(Packet(env.now, 2, 3)) is None  # A departure still counts.
    env.run(until=seconds(4))
    assert port.byte_size == port.packet_count == port.busy == 0
    assert not port.store.items and not arrivals
    assert wire.store.items == [first, second] and wire.packets_rec == 2
    env.run()
    assert arrivals == [(seconds(11), first, seconds(1)), (seconds(13), second, seconds(3))]
    assert first.perhop_time == second.perhop_time == {"port": 0}


def test_port_origin_orders_tied_arrivals() -> None:
    env = simpy.Environment()
    ids: list[int] = []

    class Sink:
        def put(self, packet: Packet) -> None:
            ids.append(packet.packet_id)

    for number, size in [(5, 2), (1, 2), (3, 3)]:
        port = Port(env, 8e9, origin=Origin(number))
        port.out = wire = Wire(env, seconds(6 - size), origin=port.origin)
        wire.out = Sink()
        port.put(Packet(0, size, number))
    assert env.peek() == seconds(6)
    for _ in range(3):
        env.step()
    assert env.peek() == float("inf")
    assert ids == [1, 3, 5]


def test_wire_reads_its_output_at_arrival() -> None:
    env = simpy.Environment()
    switch = SimplePacketSwitch(env, 1, 8e9, 1)
    switch.demux.fib = {0: 0}
    port = switch.ports[0]
    assert isinstance(port, Port)
    port.out = wire = Wire(env, 4.6e-9, origin=port.origin)
    wire.out = original = PacketSink(env)
    switch.put(Packet(0, 2, 1))
    env.run(until=seconds(3))
    assert not port.store.items
    wire.out = replacement = PacketSink(env)
    env.run()
    assert not original.arrivals
    assert replacement.arrivals[0] == [seconds(7)]


@pytest.mark.parametrize("read_first", [True, False])
def test_a_port_can_mix_booked_and_ordinary_transmissions(read_first: bool) -> None:
    env = simpy.Environment()
    port = Port(env, 8e9, waiting_limit=4)
    wire = Wire(env, seconds(5), origin=port.origin)
    wire.out = far = PacketSink(env)
    near = PacketSink(env)
    packets = [Packet(0, 1, i) for i in range(4)]
    for packet, out in zip(packets, [wire, near, wire, near], strict=True):
        port.out = out
        port.put(packet)

    # Only ordinary departures have an event. They stay resident until it runs.
    assert env.peek() == seconds(2)
    env.timeout(seconds(2))
    env.step()  # A SimPy timeout precedes the port's event at the same instant.
    if read_first:
        assert port.store.items == packets[1:]
        assert wire.store.items == [packets[0]]
    env.step()
    assert port.store.items == packets[2:]
    assert port.byte_size == 2
    env.run(until=seconds(4))
    assert port.store.items == packets[3:]
    assert wire.store.items == packets[::2]
    env.run()
    assert port.packet_count == 0 and wire.packets_rec == 2
    assert near.arrivals[0] == [seconds(2), seconds(4)]
    assert far.arrivals[0] == [seconds(6), seconds(8)]


def test_two_ports_sharing_a_fixed_wire_enter_in_departure_order() -> None:
    env = simpy.Environment()
    wire = Wire(env, seconds(7))
    wire.out = sink = PacketSink(env)
    slow = Port(env, 8e9, origin=Origin(2))
    fast = Port(env, 8e9, origin=Origin(1))
    slow.out = fast.out = wire
    late, early, tied = Packet(0, 4, 1), Packet(0, 1, 2), Packet(0, 3, 3)
    slow.put(late)
    fast.put(early)
    fast.put(tied)
    assert env.peek() == seconds(1)
    env.run(until=seconds(5))
    assert wire.store.items == [early, tied, late]
    env.run()
    assert sink.arrivals[0] == [seconds(8), seconds(11), seconds(11)]
    assert sink.packet_sizes[0] == [1, 3, 4]


@pytest.mark.parametrize("now", [1, 3, 4, 7])
def test_another_sender_cannot_enter_through_the_last_booked_instant(now: int) -> None:
    env = simpy.Environment()
    port = Port(env, 8e9)
    port.out = wire = Wire(env, seconds(10), origin=port.origin)
    wire.out = sink = PacketSink(env)
    port.put(Packet(0, 3, 0))
    port.put(Packet(0, 4, 1))

    # A put before or at the last booking (7 ns) could change FIFO order.
    env.run(until=seconds(now))
    with pytest.raises(ValueError, match="wire.delay_dist = lambda: delay"):
        wire.put(Packet(env.now, 1, 2))

    # After that entry the wire can still have both packets in flight.
    env.run(until=seconds(8))
    assert wire.packets_rec == 2
    wire.put(Packet(env.now, 1, 3))
    env.run()
    assert sink.packet_sizes[0] == [3, 4, 1]
    assert sink.arrivals[0] == [seconds(t) for t in (13, 17, 18)]


def test_a_second_port_with_the_same_origin_cannot_book_an_earlier_entry() -> None:
    env = simpy.Environment()
    slow = Port(env, 1e9)
    slow.out = wire = Wire(env, seconds(10), origin=slow.origin)
    wire.out = PacketSink(env)
    fast = Port(env, 8e9, origin=slow.origin)
    fast.out = wire
    # The slow port sends until 8 ns, the fast one would be done at 1 ns.
    slow.put(Packet(0, 1, 1))
    with pytest.raises(ValueError, match="has one sender"):
        fast.put(Packet(0, 1, 2))


@pytest.mark.parametrize("change", ["loss", "debug", "tap"])
def test_a_port_books_only_behind_booked_packets(change: str) -> None:
    env = simpy.Environment()
    port = Port(env, 8e9)
    port.out = wire = Wire(env, seconds(10), origin=port.origin)
    wire.out = sink = PacketSink(env)

    # Each of these gives a packet an event of its own when it enters the wire.
    if change == "loss":
        wire.loss_dist = lambda packet_id: 1
    elif change == "debug":
        wire.debug = True
    else:
        port.out = Recorder(env).departure(wire, link=0, source=0, target=1)
    for packet_id in range(3):
        port.put(Packet(0, 2, packet_id))

    # It ends at 3 ns, with two packets still in the port. The next one, at
    # 5 ns, must not book ahead of them. The last one finds the port idle.
    env.run(until=seconds(3))
    wire.loss_dist, wire.debug, port.out = None, False, wire
    call_at(env, 5, port.put, Packet(0, 2, 3))
    call_at(env, 20, port.put, Packet(0, 2, 4))
    env.run()
    lost = 1 if change == "loss" else 0
    assert sink.arrivals[0] == [seconds(t) for t in (12, 14, 16, 18, 32)[lost:]]
    assert port.packet_count == 0 and wire.packets_rec == 5


def test_can_change_wire_settings_only_after_all_booked_entries() -> None:
    env = simpy.Environment()
    port = Port(env, 8e9)
    port.out = wire = Wire(env, seconds(7), origin=port.origin)
    wire.out = sink = PacketSink(env)
    port.put(Packet(0, 1, 0))
    port.put(Packet(0, 2, 1))
    env.run(until=seconds(2))
    assert wire.packets_rec == 1
    with pytest.raises(ValueError, match="before the run"):
        wire.loss_dist = lambda packet_id: 1
    with pytest.raises(ValueError, match="before the run"):
        wire.delay_dist = lambda: 0
    with pytest.raises(ValueError, match="before the run"):
        wire.debug = True
    assert wire.fixed_ns == 7

    # The last entry is at 3 ns. Changes now cannot affect packets in flight.
    env.run(until=seconds(3))
    wire.loss_dist = lambda packet_id: float(packet_id == 2)
    wire.delay_dist = seconds(1)
    assert not wire.fixed_ns
    port.put(Packet(env.now, 1, 2))
    port.put(Packet(env.now, 1, 3))
    env.run()
    assert wire.packets_rec == 4
    # The short new delay cannot let the survivor overtake the older packets.
    assert sink.arrivals[0] == [seconds(8), seconds(10), seconds(10)]
    wire.loss_dist = None
    assert wire.fixed_ns == 1
    wire.debug = True
    assert not wire.fixed_ns


def test_a_loss_function_can_change_its_answer_during_service() -> None:
    env = simpy.Environment()
    port = Port(env, 8e9)
    drop = False

    def loss(packet_id: int) -> float:
        return float(drop)

    port.out = wire = Wire(env, seconds(7), loss, origin=port.origin)
    wire.out = sink = PacketSink(env)
    port.put(Packet(0, 1, 1))
    port.put(Packet(0, 2, 2))
    env.run(until=seconds(2))
    drop = True
    env.run()
    assert wire.packets_rec == 2
    assert sink.arrivals[0] == [seconds(8)]


def test_rate_zero_releases_before_propagation() -> None:
    env = simpy.Environment()
    port = Port(env, 0, qlimit=1)
    port.out = wire = Wire(env, seconds(5), origin=port.origin)
    wire.out = sink = PacketSink(env)
    assert port.put(Packet(0, 1, 1)) is not None
    assert port.byte_size == port.packet_count == port.busy == 0
    assert port.put(Packet(0, 1, 2)) is None
    env.run(until=seconds(1))
    assert port.put(Packet(env.now, 1, 3)) is not None
    env.run()
    assert sink.arrivals[0] == [seconds(5), seconds(6)]


def test_enabling_sharing_on_an_empty_port_only_retains_new_packets() -> None:
    env = simpy.Environment()
    port = Port(env, 8e9)
    port.out = wire = Wire(env, seconds(5), origin=port.origin)
    wire.out = sink = PacketSink(env)
    port.put(Packet(0, 1, 1))
    env.run(until=seconds(2))
    port.zero_downstream_buffer = True
    port.out = stage = FIFOServer(env, 8e9, zero_buffer=True)
    stage.out = wire
    port.put(Packet(env.now, 1, 2))
    env.run()
    assert sink.arrivals[0] == [seconds(6), seconds(9)]
    assert stage.packets_received == 1
    assert port.packet_count == port.byte_size == 0


@pytest.mark.parametrize("read_first", [False, True])
def test_waiting_limit_counts_a_start_at_this_instant(read_first: bool) -> None:
    env = simpy.Environment()
    port = Port(env, 8e9, waiting_limit=1)
    port.out = wire = Wire(env, seconds(7), origin=port.origin)
    wire.out = sink = PacketSink(env)
    port.put(Packet(0, 2, 1))
    env.run(until=seconds(1))
    assert port.put(Packet(env.now, 2, 2)) is not None
    env.run(until=seconds(2))
    if read_first:
        assert port.busy_packet_size == 2 and port.packet_count == 1
    assert port.put(Packet(env.now, 1, 3)) is None
    env.run(until=seconds(3))
    assert port.put(Packet(env.now, 1, 4)) is not None
    env.run()
    assert sink.arrivals[0] == [seconds(t) for t in (9, 11, 12)]


@pytest.mark.parametrize("rate", [0, 8e9])
def test_last_stage_releases_the_packet_before_propagation(
    rate: float,
) -> None:
    env = simpy.Environment()
    switch = SimplePacketSwitch(env, 1, rate, 1)
    switch.demux.fib = {0: 0}
    port = switch.ports[0]
    assert isinstance(port, Port)
    port.zero_downstream_buffer = True
    port.out = stage = FIFOServer(env, 4e9, zero_buffer=True)
    stage.out = wire = Wire(env, seconds(5), origin=stage.origin)
    wire.out = sink = PacketSink(env)
    packet = Packet(0, 2, 1)
    switch.put(packet)
    end = 2 if rate else 0
    env.run(until=seconds(end + 1))
    assert port.busy == 0 and port.store.items == [packet]
    with pytest.raises(ValueError, match="while the port is empty"):
        port.zero_downstream_buffer = False
    assert switch.put(Packet(env.now, 1, 2)) is None
    assert stage.packets_received == 1 and wire.packets_rec == 0
    assert port.byte_size == 2 and port.packet_count == 1
    while env.peek() <= seconds(end + 4):
        env.step()  # Include the downstream release at the end of serialization.
    assert wire.store.items == [packet] and packet.current_time == seconds(end + 4)
    assert not port.store.items and port.packet_count == port.byte_size == 0
    assert switch.put(Packet(env.now, 1, 3)) is None  # Tied with the release.
    port.zero_downstream_buffer = False
    assert not port.zero_downstream_buffer and not port.store.items
    env.run()
    assert sink.arrivals[0] == [seconds(end + 9)]


@pytest.mark.parametrize("lossy", [False, True])
def test_tap_or_loss_draw_runs_at_departure(lossy: bool) -> None:
    env = simpy.Environment()
    port = Port(env, 8e9)
    departures: list[float] = []
    arrivals: list[float] = []

    def loss(packet_id: int) -> float:
        departures.append(env.now)
        return float(packet_id == 1)

    wire = Wire(env, 1.6e-9, loss_dist=loss if lossy else None, origin=port.origin)

    class Tap:
        def put(self, packet: Packet) -> None:
            departures.append(env.now)
            wire.put(packet)

    class Sink:
        def put(self, packet: Packet) -> None:
            arrivals.append(env.now)

    port.out = wire if lossy else Tap()
    wire.out = Sink()
    for i in range(2):
        port.put(Packet(0, 1, i))
    assert env.peek() == seconds(1)
    env.run()
    assert departures == [seconds(1), seconds(2)]
    assert wire.packets_rec == 2
    assert arrivals == ([seconds(3)] if lossy else [seconds(3), seconds(4)])


@pytest.mark.parametrize("stage_first", [False, True])
@pytest.mark.parametrize("delay", [None, 0, 5])
def test_switch_releases_after_both_stages_before_propagation(
    stage_first: bool,
    delay: int | None,
) -> None:
    env = simpy.Environment()
    switch = FairPacketSwitch(env, 1, 8e9, 1, [1], "DRR")
    switch.demux.fib = {0: 0}
    buffer, scheduler = switch.egress_ports[0], switch.ports[0]
    stage = FIFOServer(env, 4e9, zero_buffer=True)
    first, last = (stage, scheduler) if stage_first else (scheduler, stage)
    first.zero_downstream_buffer = True
    buffer.out, first.out = first, last
    sink = PacketSink(env)
    if delay is None:
        last.out = sink
    else:
        last.out = Wire(env, seconds(delay), origin=last.origin)
        last.out.out = sink
    # Two bytes take 2 ns at the switch and 4 ns at the extra stage.
    assert switch.put(Packet(0, 2, 1)) is not None
    env.run(until=seconds(5))
    assert buffer.packet_count == 1 and buffer.byte_size == 2
    assert switch.put(Packet(env.now, 2, 2)) is None
    env.run(until=seconds(7))
    assert buffer.packet_count == buffer.byte_size == 0
    assert switch.put(Packet(env.now, 2, 3)) is not None
    env.run()
    assert sink.arrivals[0] == [seconds(t + (delay or 0)) for t in (6, 13)]
    assert (buffer.packets_received, buffer.packets_dropped) == (3, 1)


def network(
    seed: int,
    hops: int,
    fixed: bool,
    patch: pytest.MonkeyPatch,
) -> tuple[list[object], list[float]]:
    """Work backwards from a sink, joining two of each tier's three ports."""
    rng = Random(seed)
    # Separate decimal sizes from exact-fit byte limits at tied departures.
    fractional = seed % 2 == 1
    patch.setattr("ns.port.red_port.random.uniform", Random(seed).uniform)
    env = simpy.Environment()
    trace: list[object] = []
    monitors: list[PortMonitor] = []
    wires: list[Wire] = []

    class Probe:
        def __init__(self, port: Port | None = None) -> None:
            self.port = port

        def put(self, packet: Packet) -> None:
            port = self.port
            current_time = packet.current_time
            admitted = port is None or port.put(packet) is not None
            trace.append(
                (
                    env.now,
                    packet.packet_id,
                    current_time,
                    packet.perhop_time.copy(),
                    admitted,
                    port.average_queue_size if isinstance(port, REDPort) else None,
                )
            )

    inputs = [Probe()]
    for level in range(hops):
        targets = inputs
        inputs = []
        shared = Wire(env, seconds(2))
        shared.out = rng.choice(targets)
        wires.append(shared)
        for i in range(3):
            by_bytes = not fractional and rng.choice([True, False])
            rate = rng.choice([4e9, 8e9, 12e9])
            delay = seconds(rng.randint(1, 5))
            if i == 1:
                port = REDPort(env, rate, 8 if by_bytes else 3, 0, 0.5, weight_factor=1)
            elif i == 2:
                port = Port(env, rng.choice([0, rate]), zero_downstream_buffer=True)
                if seed % 3 == 0:
                    delay = 0
            else:
                port = Port(env, rate)
            port.element_id = level * 3 + i
            port.limit_bytes = by_bytes
            port.qlimit = rng.randint(4, 14) if by_bytes else rng.randint(1, 5)
            port.waiting_limit = rng.randrange(4)
            sender: Port | SPServer = port
            target = shared
            if port.zero_downstream_buffer:
                first = FIFOServer(
                    env,
                    16e9,
                    zero_buffer=True,
                    zero_downstream_buffer=True,
                )
                last = SPServer(env, 4e9, [1, 2], zero_buffer=True)
                first.out = last
                port.out = first
                sender = last
                target = shared if seed % 3 == 1 else rng.choice(targets)
            sender.out = wire = Wire(
                env, delay if fixed else lambda d=delay: d, origin=sender.origin
            )
            wire.out = target
            inputs.append(Probe(port))
            for total in (False, True):
                monitors.append(PortMonitor(env, port, lambda: seconds(2), total))

    source = Origin()
    now = 0
    for i in range(80):
        now += rng.choice([0, 0, 1, 2])
        size = rng.choice([0.1, 0.2, 1, 2, 3.5, 4]) if fractional else rng.randint(1, 4)
        packet = Packet(seconds(now), size, i, flow_id=i % 2)
        key = source.draw() if i % 2 else None
        call_at(env, now, rng.choice(inputs).put, packet, key=key)
    env.run(until=seconds(now + 200))
    samples: list[float] = []
    for monitor in monitors:
        port = monitor.port
        trace.append(
            (
                monitor.sizes,
                port.packets_received,
                port.packets_dropped,
                port.packet_count,
                port.byte_size,
            )
        )
        samples.extend(monitor.sizes_byte)
    trace.append([wire.packets_rec for wire in wires])
    return trace, samples


@pytest.mark.parametrize("hops", range(1, 5))
def test_random_networks_match_fixed_draws(
    hops: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for seed in range(16):
        expected, sizes = network(seed, hops, False, monkeypatch)
        actual, observed = network(seed, hops, True, monkeypatch)
        assert actual == expected, seed
        if seed % 2:
            assert observed == pytest.approx(sizes, rel=0, abs=1e-12), seed
        else:
            assert observed == sizes, seed


@pytest.mark.parametrize("server", ["DRR", "FIFO with credits"])
def test_a_scheduled_output_refuses_a_delay(server: str) -> None:
    env = simpy.Environment()
    switch = (
        FairPacketSwitch(env, 1, 8e9, 4, [1], "DRR")
        if server == "DRR"
        else SimplePacketSwitch(env, 1, 8e9, 4, credit=[None])
    )
    port = switch.ports[0]
    assert isinstance(port, Scheduler)
    assert port.delay == 0
    with pytest.raises(ValueError, match="Connect its out to a Wire"):
        port.delay = 5e-6
