"""Service phases, admission, retention and event costs shared by schedulers."""

from collections.abc import Callable, Generator
from math import inf

import pytest
import simpy

from ns.packet.packet import Packet
from ns.scheduler.drr import DRRServer
from ns.scheduler.monitor import ServerMonitor
from ns.scheduler.sp import SPServer
from ns.scheduler.virtual_clock import VirtualClockServer
from ns.scheduler.wfq import WFQServer
from ns.scheduler.wrr import WRRServer
from ns.switch.fair import FairPacketSwitch
from ns.utils.retained_store import RetainedStore, remove_packet
from ns.utils.schedule import SERVICE, TIMER, Origin, call_at, seconds, to_ns


SERVERS = [SPServer, DRRServer, WRRServer, VirtualClockServer, WFQServer]
type ServerType = type[
    SPServer | DRRServer | WRRServer | VirtualClockServer | WFQServer
]


class Recorder:
    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.departures: list[tuple[int, int]] = []

    def put(self, packet: Packet) -> None:
        self.departures.append((packet.packet_id, to_ns(self.env.now)))


@pytest.mark.parametrize("kind", SERVERS)
def test_two_events_per_packet_and_none_when_idle(kind: ServerType) -> None:
    env = simpy.Environment()
    server = kind(env, 3_000_000_000, [1])
    server.out = sink = Recorder(env)
    assert env.peek() == inf

    for count in (5, 1):
        start = to_ns(env.now)
        for i in range(count):
            server.put(Packet(env.now, 1, i))
        steps = 0
        while env.peek() != inf:
            env.step()
            steps += 1
        # One byte takes 8/3 ns, rounded up separately for every packet.
        assert sink.departures == [(i, start + 3 * (i + 1)) for i in range(count)]
        assert steps == 2 * count
        sink.departures.clear()


@pytest.mark.parametrize("kind", SERVERS)
def test_waiting_limit_and_yielding_a_shared_admission_event(kind: ServerType) -> None:
    env = simpy.Environment()
    server = kind(env, 8_000_000_000, [1], waiting_limit=1)
    server.out = sink = Recorder(env)

    def send() -> Generator[simpy.Event, None, None]:
        """Fill the one waiting slot, then reuse it during serialization."""
        admitted = server.put(Packet(0, 10, 0))
        assert admitted is not None and admitted.processed
        yield admitted
        assert env.now == 0
        assert server.put(Packet(0, 10, 1)) is None
        yield env.timeout(seconds(1))
        current = server.packet_in_service()
        assert current is not None and current.packet_id == 0
        assert server.put(Packet(env.now, 5, 2)) is admitted
        yield admitted
        assert server.put(Packet(env.now, 10, 3)) is None
        assert server.size(0) == server.total_packets() == 1
        assert server.byte_size(0) == 5

    env.process(send())
    env.run()
    assert sink.departures == [(0, 10), (2, 15)]
    assert server.packets_received == 4
    assert server.packets_dropped == 2
    assert server.total_packets() == server.byte_size(0) == 0


def test_drop_releases_only_the_rejected_upstream_object() -> None:
    env = simpy.Environment()
    server = SPServer(env, 800, [1], zero_buffer=True, waiting_limit=1)
    server.out = sink = Recorder(env)
    store = simpy.Store(env)
    released: list[Packet] = []
    kept, dropped = Packet(0, 100, 0), Packet(0, 100, 1)
    store.put(kept)
    store.put(dropped)
    assert server.put(kept, released.append, store) is not None
    assert server.put(dropped, released.append, store) is None
    assert released == [dropped]
    assert store.items == [kept]
    env.run()
    assert released == [dropped, kept]
    assert not store.items
    assert sink.departures == [(0, to_ns(1))]


@pytest.mark.parametrize("kind", SERVERS)
def test_remapping_a_flow_affects_only_later_arrivals(kind: ServerType) -> None:
    env = simpy.Environment()
    mapping = {7: "first"}
    server = kind(
        env,
        800,
        {"first": 1, "next": 1},
        flow_classes=lambda p: mapping[p.flow_id],
        zero_downstream_buffer=True,
    )
    sent: list[int] = []

    class Consumer:
        def put(
            self,
            packet: Packet,
            upstream_store: RetainedStore,
            upstream_update: Callable[[Packet], None],
        ) -> None:
            assert remove_packet(upstream_store, packet) is packet
            upstream_update(packet)
            sent.append(packet.packet_id)

    server.out = Consumer()
    monitor = ServerMonitor(env, server, lambda: 0.25, pkt_in_service_included=True)
    server.put(Packet(0, 100, 0, flow_id=7))
    mapping[7] = "next"
    server.put(Packet(0, 100, 1, flow_id=7))
    env.run(until=0.5)
    assert server.size("first") == 0
    assert server.size("next") == 1
    assert monitor.sizes == {"first": [1], "next": [1]}
    env.run(until=2.1)
    assert sent == [0, 1]
    assert server.size("next") == server.byte_size("next") == 0


def test_service_start_counts_as_waiting_for_admission_at_the_same_instant() -> None:
    env = simpy.Environment()
    server = SPServer(env, 800, [1], origin=Origin(1), waiting_limit=1)
    server.out = sink = Recorder(env)
    first = Packet(0, 100, 0)
    server.put(first)

    def late_arrival(packet: Packet) -> None:
        assert server.packet_in_service() is first
        assert server.total_packets() == 0
        assert server.put(packet) is None

    call_at(env, 0, late_arrival, Packet(0, 10, 1), SERVICE, Origin(2).draw())
    env.run()
    assert sink.departures == [(0, to_ns(1))]


def test_waiting_limit_cannot_be_negative() -> None:
    with pytest.raises(ValueError, match="waiting_limit"):
        SPServer(simpy.Environment(), 800, [1], waiting_limit=-1)


def test_service_follows_arrivals_and_timers_even_at_completion() -> None:
    env = simpy.Environment()
    server = SPServer(env, 8_000_000_000, [1, 2, 3])
    server.out = sink = Recorder(env)
    server.put(Packet(0, 1, 0))
    call_at(env, 0, server.put, Packet(0, 1, 1, flow_id=1), TIMER)
    call_at(env, 1, server.put, Packet(0, 1, 2, flow_id=1))
    call_at(env, 1, server.put, Packet(0, 1, 3, flow_id=2), TIMER)
    env.run()
    assert sink.departures == [(1, 1), (3, 2), (2, 3), (0, 4)]


def test_choices_at_the_same_instant_follow_origin_order() -> None:
    env = simpy.Environment()
    sink = Recorder(env)
    servers = {
        node: SPServer(env, 8_000_000_000, [1], origin=Origin(node)) for node in (2, 1)
    }
    for node, server in servers.items():
        server.out = sink
        server.put(Packet(0, 1, node))
    env.step()
    assert servers[1].packet_in_service() is not None
    assert servers[2].total_packets() == 1
    env.run()
    assert sink.departures == [(1, 1), (2, 1)]


def test_deliveries_in_origin_order_beat_a_timer_at_the_same_instant() -> None:
    env = simpy.Environment()
    slow = SPServer(env, 8_000_000_000, [1], origin=Origin(2))
    fast = SPServer(env, 8_000_000_000, [1], origin=Origin(1))
    slow.out = fast.out = sink = Recorder(env)
    # Port 2 schedules its delivery first. Both links finish at 2 ns.
    slow.put(Packet(0, 2, 2))
    call_at(env, 1, fast.put, Packet(seconds(1), 1, 1))
    call_at(env, 2, sink.put, Packet(0, 1, 3), TIMER)
    env.run()
    assert sink.departures == [(1, 2), (2, 2), (3, 2)]


@pytest.mark.parametrize("kind", SERVERS)
def test_fractional_bytes_round_each_transmission_up(kind: ServerType) -> None:
    env = simpy.Environment()
    server = kind(env, 3_000_000_000, [1])
    server.out = sink = Recorder(env)
    for i, size in enumerate((1.25, 0.1, 0.2)):
        server.put(Packet(0, size, i))
    # At 3 bits per nanosecond, 10, 0.8 and 1.6 bits take 4, 1 and 1 ns.
    env.run()
    assert sink.departures == [(0, 4), (1, 5), (2, 6)]
    assert server.byte_size(0) == 0


def test_drr_switch_uses_two_events_per_hop_including_its_buffer() -> None:
    env = simpy.Environment()
    switches = [
        FairPacketSwitch(env, 2, 8_000_000_000, 8, [1, 2], "DRR") for _ in range(3)
    ]
    sink = Recorder(env)
    for switch in switches:
        switch.demux.fib = {0: 1, 1: 1}
    for switch, target in zip(switches, [*switches[1:], sink], strict=True):
        switch.ports[1].out = target
    for i in range(8):
        switches[0].put(Packet(0, 100, i, flow_id=i % 2))

    steps = 0
    while env.peek() != inf:
        env.step()
        steps += 1
    assert len(sink.departures) == 8
    assert steps == 2 * 8 * len(switches)
    assert all(s.egress_ports[1].byte_size == 0 for s in switches)
