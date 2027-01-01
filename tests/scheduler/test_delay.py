"""Service ends before propagation, even when there is no event at departure."""

from math import inf

import pytest
import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.monitor import PortMonitor
from ns.port.port import Port
from ns.port.wire import Wire
from ns.scheduler.credit import Credit
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.monitor import ServerMonitor
from ns.scheduler.pfc import PFC
from ns.scheduler.sp import SPServer
from ns.scheduler.wrr import WRRServer
from ns.switch.fair import FairPacketSwitch
from ns.utils.recorder import Tap
from ns.utils.schedule import TIMER, Origin, call_at, seconds


@pytest.mark.parametrize("zero_buffer", [False, True])
def test_queued_packets_can_share_the_link_in_flight(zero_buffer: bool) -> None:
    env = simpy.Environment()
    port = FIFOServer(env, 8e9, zero_buffer=zero_buffer)
    port.out = wire = Wire(env, seconds(100), origin=port.origin)
    arrivals: list[tuple[int, float, float]] = []

    def record(packet: Packet) -> None:
        arrivals.append((packet.packet_id, env.now, packet.current_time))

    wire.out = Tap(record)
    first = Packet(0, 10, 1)
    port.put(first)
    env.step()
    assert env.peek() == seconds(110)  # No departure event or idle choice.
    assert port.current_packet is first
    assert getattr(first, "upstream", None) is port
    assert first.current_time == seconds(10)
    assert wire.packets_rec == 0 and not wire.store.items

    # An arrival during service asks for one choice when the link becomes free.
    env.timeout(seconds(4))
    env.step()
    port.put(Packet(env.now, 5, 2))
    port.put(Packet(env.now, 3, 3))
    for when in (10, 15, 110, 115, 118):
        assert env.peek() == seconds(when)
        env.step()
        assert first.current_time == seconds(10)
    assert env.peek() == inf
    assert wire.packets_rec == 3 and not wire.store.items
    assert arrivals == [
        (1, seconds(110), seconds(10)),
        (2, seconds(115), seconds(15)),
        (3, seconds(118), seconds(18)),
    ]
    assert port.current_class is port.current_packet is None


def test_a_wire_with_its_own_origin_keeps_the_departure_event() -> None:
    env = simpy.Environment()
    port = FIFOServer(env, 8e9)
    port.out = wire = Wire(env, seconds(100))
    wire.out = sink = PacketSink(env)
    packet = Packet(0, 10, 0)
    port.put(packet)

    # A second sender could enter in this same nanosecond. Service ends
    # when the departure event runs, even if someone looks just before it.
    env.run(until=seconds(10))
    assert port.packet_in_service() is packet
    assert wire.packets_rec == 0
    env.run(until=seconds(11))
    assert port.current_packet is None
    assert wire.store.items == [packet]
    env.run()
    assert sink.arrivals[0] == [seconds(110)]


@pytest.mark.parametrize("change", ["loss", "debug", "delay", "tap"])
def test_booking_resumes_after_the_last_ordinary_entry(change: str) -> None:
    env = simpy.Environment()
    port = FIFOServer(env, 8e9)
    delay = seconds(10)
    port.out = wire = Wire(env, delay, origin=port.origin)
    wire.out = sink = PacketSink(env)
    seen: list[float] = []

    def observe(packet: Packet) -> None:
        seen.append(env.now)
        wire.put(packet)

    if change == "loss":
        wire.loss_dist = lambda packet_id: 1
    elif change == "debug":
        wire.debug = True
    elif change == "delay":
        wire.delay_dist = lambda: delay
    else:
        port.out = Tap(observe)

    packets = [Packet(0, 2, i) for i in range(4)]
    for packet in packets:
        port.put(packet)

    # The second packet already has a departure event. It must enter the
    # wire at 4 ns before the scheduler books the third at that same instant.
    env.run(until=seconds(3))
    wire.loss_dist = None
    wire.debug = False
    wire.delay_dist = delay
    port.out = wire
    while env.peek() <= seconds(6):
        env.step()
    assert port.current_packet is packets[-1]
    assert wire.packets_rec == 3
    assert env.peek() == seconds(14 if change == "loss" else 12)
    env.run()
    assert seen == ([seconds(2), seconds(4)] if change == "tap" else [])
    expected = [14, 16, 18] if change == "loss" else [12, 14, 16, 18]
    assert sink.arrivals[0] == [seconds(t) for t in expected]


@pytest.mark.parametrize("limit_bytes", [False, True])
@pytest.mark.parametrize("read_first", [False, True])
def test_departure_frees_the_buffer_but_still_counts_for_admission(
    limit_bytes: bool, read_first: bool
) -> None:
    env = simpy.Environment()
    switch = FairPacketSwitch(env, 1, 8e9, 10 if limit_bytes else 1, [1], "DRR", element_id="s")
    port, buffer = switch.ports[0], switch.egress_ports[0]
    buffer.limit_bytes = limit_bytes
    port.out = wire = Wire(env, seconds(100), origin=port.origin)
    wire.out = sink = PacketSink(env)
    packet = Packet(0, 10, 0)
    port.put(packet)

    env.run(until=seconds(9))
    assert buffer.packet_count == 1 and buffer.byte_size == 10
    assert port.current_class == 0 and port.packet_in_service() is packet
    env.run(until=seconds(10))
    if read_first:
        assert buffer.byte_size == buffer.packet_count == 0
        assert port.current_class is None
    assert port.put(Packet(env.now, 1, 1)) is None
    assert port.current_packet is port.current_class is None
    assert buffer.packet_count == buffer.byte_size == 0

    env.run(until=seconds(11))
    assert port.put(Packet(env.now, 10, 2)) is not None
    env.run()
    assert buffer.packet_count == buffer.byte_size == 0
    assert (buffer.packets_received, buffer.packets_dropped) == (3, 1)
    assert packet.perhop_time == {"s_0": 0}
    assert sink.arrivals[0] == [seconds(110), seconds(121)]


def test_monitors_count_service_but_never_propagation() -> None:
    env = simpy.Environment()
    switch = FairPacketSwitch(env, 1, 8e9, 2, [1], "WFQ")
    port, buffer = switch.ports[0], switch.egress_ports[0]
    port.out = wire = Wire(env, seconds(100), origin=port.origin)
    wire.out = PacketSink(env)
    resident = PortMonitor(env, buffer, lambda: seconds(5))
    service = ServerMonitor(env, port, lambda: seconds(5), True)
    waiting = ServerMonitor(env, port, lambda: seconds(5))
    for i, size in enumerate((10, 5)):
        port.put(Packet(0, size, i))

    env.run(until=seconds(21))
    assert resident.sizes == service.sizes[0] == [2, 1, 0, 0]
    assert resident.sizes_byte == service.byte_sizes[0] == [15, 5, 0, 0]
    assert waiting.sizes[0] == [1, 0, 0, 0]


@pytest.mark.parametrize("share", [False, True])
def test_a_stage_inserted_before_the_scheduler_sees_the_free_buffer(share: bool) -> None:
    env = simpy.Environment()
    switch = FairPacketSwitch(env, 1, 8e9, 1, [1], "DRR")
    port, buffer = switch.ports[0], switch.egress_ports[0]
    port.out = wire = Wire(env, seconds(100), origin=port.origin)
    wire.out = sink = PacketSink(env)
    buffer.put(Packet(0, 10, 0))

    # Change the chain while the first packet is propagating. No observer
    # has yet read the counters since service ended at 10 ns.
    env.run(until=seconds(11))
    buffer.out = stage = FIFOServer(env, 8e9, zero_buffer=True, zero_downstream_buffer=share)
    stage.out = port
    assert buffer.put(Packet(env.now, 1, 1)) is not None
    assert buffer.packet_count == 1

    # The inserted stage released its place at 12 ns or passed the release on.
    env.run(until=seconds(13))
    assert buffer.packet_count == int(share)
    env.run(until=seconds(14))

    buffer.out = port
    assert buffer.put(Packet(env.now, 1, 2)) is not None
    assert buffer.packet_count == 1
    env.run()
    assert buffer.packet_count == 0 and buffer.packets_dropped == 0
    assert buffer.packets_received == 3
    assert sink.arrivals[0] == [seconds(110), seconds(113), seconds(115)]


def test_delayed_arrivals_use_the_sending_port_origin_and_precede_timers() -> None:
    env = simpy.Environment()
    seen: list[int] = []
    sink = Tap(lambda packet: seen.append(packet.packet_id))
    for number, size in [(5, 2), (1, 2), (3, 3)]:
        port = SPServer(env, 8e9, [1], origin=Origin(number))
        port.out = wire = Wire(env, seconds(6 - size), origin=port.origin)
        wire.out = sink
        port.put(Packet(0, size, number))
    call_at(env, 6, seen.append, 0, TIMER)
    env.run()
    assert seen == [1, 3, 5, 0]


@pytest.mark.parametrize("wake", [6, 10, 18])
@pytest.mark.parametrize("control", ["pause", "credit"])
def test_wait_for_both_the_link_and_permission_to_send(control: str, wake: int) -> None:
    env = simpy.Environment()
    credit = Credit(1, 10) if control == "credit" else None
    port = FIFOServer(env, 8e9, credit=credit)
    port.out = wire = Wire(env, seconds(30), origin=port.origin)
    wire.out = sink = PacketSink(env)
    port.put(Packet(0, 10, 0))
    port.put(Packet(0, 10, 1))
    env.step()

    # A PAUSE withdraws the booked choice, so the arrival at 40 ns comes next.
    # A link with credits keeps the departure event at 10 ns.
    if credit is None:
        port.pause(0)
    assert env.peek() == seconds(40 if credit is None else 10)
    if credit is None:
        call_at(env, wake, port.resume, 0)
    else:
        call_at(env, wake, port.refund, 1)
    env.run()
    assert sink.arrivals[0] == [seconds(40), seconds(max(10, wake) + 40)]


@pytest.mark.parametrize("book_first", [False, True])
def test_the_scheduler_reads_its_output_at_each_choice(book_first: bool) -> None:
    env = simpy.Environment()
    port = FIFOServer(env, 8e9)
    port.out = unused = PacketSink(env)
    wire = Wire(env, 4.6e-9, origin=port.origin)
    wire.out = far = PacketSink(env)
    near = PacketSink(env)
    first, second = Packet(0, 10, 0), Packet(0, 20, 1)
    port.put(first)
    port.put(second)

    # Both packets have arrived. Choose the first now and the second at 10 ns.
    port.out = wire if book_first else near
    env.run(until=seconds(5))
    port.out = near if book_first else wire
    env.run(until=seconds(12))
    port.out = unused
    env.run(until=seconds(16))
    assert port.current_packet is second
    env.run()
    assert not unused.arrivals
    assert near.arrivals[0] == [seconds(30 if book_first else 10)]
    assert far.arrivals[0] == [seconds(15 if book_first else 35)]


def test_shared_buffer_release_is_at_the_last_departure_before_propagation() -> None:
    env = simpy.Environment()
    buffer = Port(env, 0, qlimit=2, zero_downstream_buffer=True)
    first = FIFOServer(env, 8e9, zero_buffer=True, zero_downstream_buffer=True)
    last = SPServer(env, 4e9, [1], zero_buffer=True)
    buffer.out, first.out = first, last
    last.out = wire = Wire(env, seconds(100), origin=last.origin)
    wire.out = sink = PacketSink(env)
    packets = [Packet(0, 10, i) for i in range(2)]
    for packet in packets:
        buffer.put(packet)

    # A retained packet needs its own release event after 10 + 20 ns of service.
    env.run(until=seconds(30))
    assert buffer.store.items == first.stores[0].items == packets
    assert wire.packets_rec == 0 and last.current_packet is packets[0]
    env.run(until=seconds(31))
    assert wire.store.items == packets[:1]
    assert buffer.store.items == first.stores[0].items == packets[1:]
    assert buffer.packet_count == 1 and buffer.byte_size == 10
    env.run(until=seconds(51))
    assert not buffer.store.items and not first.stores[0].items
    assert buffer.packet_count == 0
    env.run()
    assert sink.arrivals[0] == [seconds(130), seconds(150)]


@pytest.mark.parametrize("function", [False, True])
@pytest.mark.parametrize("change", ["pause", "weight"])
def test_credits_are_counted_when_the_link_becomes_free(change: str, function: bool) -> None:
    """A setting changes the next winner while the first packet is being sent."""
    env = simpy.Environment()
    credit = Credit(4, 100, reverse_delay=1e-6)
    port = WRRServer(env, 8e9, [2, 1], credit=credit)
    port.out = wire = Wire(env, (lambda: 1e-6) if function else 1e-6, origin=port.origin)
    wire.out = receiver = FIFOServer(env, 8e9)
    receiver.out = sink = PacketSink(env)

    # The first packet takes two of the four credits and leaves at 200 ns. Flow
    # 0 may send a second packet in this round. Flow 1 needs the other size.
    sizes = {"pause": (200, 300, 100), "weight": (200, 100, 300)}[change]
    for number, (flow, size) in enumerate(zip((0, 0, 1), sizes, strict=True)):
        port.put(Packet(0, size, number, flow_id=flow))
    env.run(until=100e-9)

    if change == "pause":
        # The large packet does not fit. Pausing its flow lets the small one go.
        port.pause(0)
        env.run(until=250e-9)
        assert port.current_packet is not None
        assert port.current_packet.packet_id == 2
        port.resume(0)
    else:
        # The small packet fits, but now it is the turn of the large one.
        port.weights[0] = 1
        env.run(until=250e-9)
        assert port.current_packet is None
        assert port.available_credits == 2

    env.run()
    assert sum(len(times) for times in sink.arrivals.values()) == 3


@pytest.mark.parametrize("fixed", [False, True])
def test_adaptive_resume_wakes_before_simultaneous_completion(fixed: bool) -> None:
    env = simpy.Environment()
    switch = Origin(1)
    policy = PFC(1000, 0, 4000).for_adaptive_switch()
    busy, held = [FIFOServer(env, 8e9, origin=switch.output(i), pfc=policy) for i in range(2)]
    arrivals: list[int] = []
    for port in (busy, held):
        delay = seconds(10) if fixed else lambda: seconds(10)
        port.out = wire = Wire(env, delay, origin=port.origin)
        wire.out = Tap(lambda p: arrivals.append(p.packet_id))

    busy.put(Packet(0, 100, 1))
    busy.put(Packet(0, 100, 2))
    held.pause(0)
    held.put(Packet(0, 100, 3))
    # The RESUME has a later origin but an earlier phase than the completion.
    call_at(env, 100, held.resume, 0, key=Origin(2).draw())
    env.run()
    assert arrivals == [1, 3, 2]


@pytest.mark.parametrize("shared", [False, True])
def test_only_shared_pfc_reserves_the_arrival_when_service_starts(shared: bool) -> None:
    env = simpy.Environment()
    switch = Origin(1)
    policy = PFC(1000, 0, 4000)
    if shared:
        policy = policy.for_adaptive_switch()

    arrivals: list[int] = []
    for slot in (0, 1):
        port = FIFOServer(env, 8e9, origin=switch.output(slot), pfc=policy)
        wire = Wire(env, seconds(10), origin=port.origin)
        port.out = Tap(wire.put)
        wire.out = Tap(lambda packet: arrivals.append(packet.packet_id))
        port.put(Packet(0, 100, slot))

    # Both packets leave at 100 ns. A sibling sends a control frame during
    # service that reaches the same neighbour with the packets at 110 ns.
    env.run(until=seconds(40))
    call_at(env, 110, arrivals.append, 2, key=switch.output(2).draw())
    env.run()
    assert arrivals == ([0, 1, 2] if shared else [2, 0, 1])
