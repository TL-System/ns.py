"""A recurring monitor must advance simulated time between observations."""

import pytest
import simpy

from ns.packet.dist_generator import DistPacketGenerator
from ns.packet.sink import PacketSink
from ns.port.monitor import PortMonitor
from ns.port.port import Port
from ns.utils.schedule import seconds


@pytest.mark.parametrize(
    "size, interval, rate, waiting",
    [
        (1000, 1.0, 8000, [0] * 8),
        # The third 0.1 s timeout lands just after the 0.3 s sample.
        (100, 0.1, 4000, [1, 1, 1, 2, 3, 3, 4, 4]),
    ],
)
def test_monitor_samples_after_same_time_deliveries(
    size: int, interval: float, rate: int, waiting: list[int]
) -> None:
    env = simpy.Environment()
    source = DistPacketGenerator(env, "source", lambda: interval, lambda: size)
    port = Port(env, rate)
    source.out = port
    port.out = PacketSink(env)
    queue = PortMonitor(env, port, lambda: interval)
    total = PortMonitor(env, port, lambda: interval, pkt_in_service_included=True)

    # Convert bytes to bits to stop just before the first delivery event.
    env.run(until=8 * size / rate)
    assert port.busy == 1
    assert port.busy_packet_size == size
    env.run(until=8.5 * interval)

    assert queue.sizes == waiting
    assert queue.sizes_byte == [n * size for n in waiting]
    assert total.sizes == [n + 1 for n in waiting]
    assert total.sizes_byte == [(n + 1) * size for n in waiting]


@pytest.mark.parametrize("interval", [0, -1, 0.4e-9, float("nan"), float("inf")])
def test_invalid_sampling_interval_fails_without_livelock(interval: float) -> None:
    env = simpy.Environment()
    PortMonitor(env, Port(env, 800), lambda: interval)
    # Bounded stepping proves rejection without hanging the baseline on t=0.
    with pytest.raises(ValueError, match="positive and finite"):
        for _ in range(5):
            env.step()


def test_sampling_intervals_round_to_whole_nanoseconds() -> None:
    env = simpy.Environment()
    monitor = PortMonitor(env, Port(env, 800), lambda: 1.6e-9)
    env.run(until=seconds(5))
    assert monitor.sizes == [0, 0]  # 2 ns, then 4 ns
