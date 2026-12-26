"""A recurring monitor must advance simulated time between observations."""

import pytest
import simpy

from ns.port.monitor import PortMonitor
from ns.port.port import Port
from ns.utils.schedule import seconds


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
