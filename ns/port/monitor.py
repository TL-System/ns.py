"""
A monitor for a Port.
"""

from collections.abc import Callable, Generator
from math import isfinite

import simpy

from ns.port.port import PortStats
from ns.utils.schedule import TIMER, ScheduledEvent, to_ns


class PortMonitor:
    """Samples queued packets/bytes and optionally the port's local service.

    Packets retained for a zero-buffer downstream element count as queued here
    until its release callback, even while that element serves them. The monitor
    looks at the port at time intervals given by the distribution dist.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    port: PortStats
        A FIFO port or the resident counters at switch.egress_ports[i].
    dist: function
        a no-parameter function returning finite intervals in seconds that
        round to at least one nanosecond
    """

    def __init__(
        self,
        env: simpy.Environment,
        port: PortStats,
        dist: Callable[[], float],
        pkt_in_service_included: bool = False,
    ) -> None:
        self.port = port
        self.env = env
        self.dist = dist
        self.sizes: list[int] = []
        self.sizes_byte: list[float] = []
        self.action = env.process(self.run())
        self.pkt_in_service_included = pkt_in_service_included

    def run(self) -> Generator[simpy.Event, None, None]:
        """Sample at each interval after deliveries at the same instant."""
        while True:
            interval = self.dist()
            delay = to_ns(interval) if isfinite(interval) else 0
            if delay <= 0:
                raise ValueError(
                    "Sampling interval must be positive and finite and round to "
                    "at least one nanosecond."
                )
            yield ScheduledEvent(self.env, to_ns(self.env.now) + delay, TIMER)

            total_byte = self.port.byte_size
            total = self.port.packet_count
            if not self.pkt_in_service_included:
                total_byte -= self.port.busy_packet_size
                total -= self.port.busy

            self.sizes.append(total)
            self.sizes_byte.append(total_byte)
