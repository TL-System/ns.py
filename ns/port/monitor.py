"""
A monitor for a Port.

It records, again and again, how many packets and bytes a port holds, so that a
script can plot or summarize the queue after the run.
"""

from collections.abc import Callable, Generator
from math import isfinite

import simpy

from ns.port.port import PortStats
from ns.utils.schedule import TIMER, ScheduledEvent, to_ns


class PortMonitor:
    """Samples queued packets/bytes and optionally the port's local service.

    "Local service" is the packet that this port itself is sending. Packets
    retained for a zero-buffer downstream element count as queued here until its
    release callback, even while that element serves them. The monitor looks at
    the port at time intervals given by the distribution dist.

    The samples are collected in the lists sizes (packets) and sizes_byte
    (bytes).

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    port: PortStats
        A FIFO port or the resident counters at switch.egress_ports[i]. The
        latter belong to a scheduler, so their samples always include the
        packet in service.
    dist: function
        a no-parameter function returning finite intervals in seconds that
        round to at least one nanosecond
    pkt_in_service_included: bool
        whether to count the packet in service. Defaults to False.
    """

    def __init__(
        self,
        env: simpy.Environment,
        port: PortStats,
        dist: Callable[[], float],
        pkt_in_service_included: bool = False,
    ) -> None:
        # What to watch, and how often.
        self.port = port
        self.env = env
        self.dist = dist

        # The samples, one entry per look: packets and bytes.
        self.sizes: list[int] = []
        self.sizes_byte: list[float] = []

        # Start sampling. The process first runs once the simulation does.
        self.action = env.process(self.run())

        self.pkt_in_service_included = pkt_in_service_included

    def run(self) -> Generator[simpy.Event, None, None]:
        """Sample at each interval after deliveries at the same instant.

        This is a SimPy process. Each wait is rounded to whole nanoseconds.
        """
        while True:
            # A wait of zero would loop forever without the clock advancing.
            interval = self.dist()
            delay = to_ns(interval) if isfinite(interval) else 0
            if delay <= 0:
                raise ValueError(
                    "Sampling interval must be positive and finite and round to "
                    "at least one nanosecond."
                )

            # TIMER events run after the packet deliveries of the same
            # nanosecond, so the sample sees their effect.
            yield ScheduledEvent(self.env, to_ns(self.env.now) + delay, TIMER)

            # Read everything that is resident.
            total_byte = self.port.byte_size
            total = self.port.packet_count

            # Leave out the packet being sent, to get the queue alone.
            if not self.pkt_in_service_included:
                total_byte -= self.port.busy_packet_size
                total -= self.port.busy

            self.sizes.append(total)
            self.sizes_byte.append(total_byte)
