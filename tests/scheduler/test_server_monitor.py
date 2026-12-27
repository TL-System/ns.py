"""Scheduler monitor samples waiting work separately from local service."""

from collections.abc import Generator

import pytest
import simpy

from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.scheduler.drr import DRRServer
from ns.scheduler.monitor import ServerMonitor
from ns.scheduler.sp import SPServer
from ns.scheduler.virtual_clock import VirtualClockServer
from ns.scheduler.wfq import WFQServer
from ns.scheduler.wrr import WRRServer


@pytest.mark.parametrize("interval", [0, -1, 1e-10, float("nan"), float("inf")])
def test_invalid_sampling_interval_fails_without_livelock(interval: float) -> None:
    env = simpy.Environment()
    ServerMonitor(env, SPServer(env, 800, {0: 1}), lambda: interval)
    with pytest.raises(ValueError, match="positive and finite"):
        for _ in range(5):
            env.step()


@pytest.mark.parametrize(
    "kind", [SPServer, DRRServer, WRRServer, WFQServer, VirtualClockServer]
)
def test_continuous_service_without_waiting(
    kind: type[SPServer | DRRServer | WRRServer | WFQServer | VirtualClockServer],
) -> None:
    env = simpy.Environment()
    server = kind(env, 8000, [1])
    server.out = PacketSink(env)
    waiting = ServerMonitor(env, server, lambda: 1)
    total = ServerMonitor(env, server, lambda: 1, pkt_in_service_included=True)

    def send() -> Generator[simpy.Event, None, None]:
        """Supply one 1000-byte packet per second, exactly the link rate."""
        for i in range(5):
            server.put(Packet(env.now, 1000, i))
            yield env.timeout(1)

    env.process(send())
    env.run(until=5.5)
    assert waiting.sizes[0] == waiting.byte_sizes[0] == [0] * 5
    assert total.sizes[0] == [1, 1, 1, 1, 0]
    assert total.byte_sizes[0] == [1000, 1000, 1000, 1000, 0]


def test_repeated_samples_follow_delivery_and_the_next_choice() -> None:
    env = simpy.Environment()
    server = SPServer(env, 800, [1])
    server.out = PacketSink(env)
    waiting = ServerMonitor(env, server, lambda: 0.1)
    total = ServerMonitor(env, server, lambda: 0.1, pkt_in_service_included=True)
    server.put(Packet(0, 30, 0))
    server.put(Packet(0, 50, 1))
    env.run(until=0.91)
    # At 0.3 s the second packet starts service. At 0.8 s it has left.
    # Repeated floating-point addition would sample late, then early.
    assert waiting.sizes[0] == [1, 1, 0, 0, 0, 0, 0, 0, 0]
    assert total.sizes[0] == [2, 2, 1, 1, 1, 1, 1, 0, 0]
    assert total.byte_sizes[0] == [80, 80, 50, 50, 50, 50, 50, 0, 0]


@pytest.mark.parametrize(
    "kind", [SPServer, DRRServer, WRRServer, WFQServer, VirtualClockServer]
)
def test_class_mapping_and_downstream_retention_are_counted_once(kind):
    env = simpy.Environment()
    port = Port(env, 0, qlimit=2, zero_downstream_buffer=True)
    scheduler = kind(
        env,
        80000,
        {"shared": 1},
        flow_classes=lambda p: "shared",
        zero_buffer=True,
        zero_downstream_buffer=True,
    )
    downstream = SPServer(
        env, 800, {"other": 1}, flow_classes=lambda p: "other", zero_buffer=True
    )
    downstream.out = PacketSink(env)
    scheduler.out = downstream
    port.out = scheduler
    waiting = ServerMonitor(env, scheduler, lambda: 0.006)
    inclusive = ServerMonitor(env, scheduler, lambda: 0.006, True)
    downstream_total = ServerMonitor(env, downstream, lambda: 0.006, True)
    port.put(Packet(0, 100, 0, flow_id=17))
    port.put(Packet(0, 40, 1, flow_id=23))
    env.run(until=0.019)
    assert waiting.sizes["shared"] == [1, 0, 0]
    assert waiting.byte_sizes["shared"] == [40, 0, 0]
    assert inclusive.sizes["shared"] == [2, 1, 0]
    assert inclusive.byte_sizes["shared"] == [140, 40, 0]
    # Upper service completed at .01 and .014 s, but lower service still owns
    # both packets. Scheduler telemetry excludes retention; port admission does
    # include it, so the same physical packets cannot acquire capacity twice.
    assert port.byte_size == 140
    assert downstream_total.sizes["other"] == [1, 2]
    assert downstream_total.byte_sizes["other"] == [100, 140]
    env.run(until=1.5)
    assert port.byte_size == 0
    assert port._packets_removed == 2
    assert inclusive.sizes["shared"][-1] == 0
    assert downstream_total.sizes["other"][-1] == 0
