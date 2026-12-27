"""Periodically sample the waiting packets and bytes of each scheduler class.

A monitor is a SimPy process that wakes up again and again, looks at a scheduler
and appends what it sees to lists, which you can plot after the run. It changes
nothing in the scheduler. The process never ends, so give `env.run` a time or an
event to stop at.
"""

from collections import defaultdict as dd
from collections.abc import Callable, Generator
from math import isfinite
from typing import Any

import simpy

from ns.utils.schedule import SERVICE, ScheduledEvent, to_ns

# A replacement arriving at a completion can enter service without waiting.
AFTER_SERVICE = SERVICE + 1


class ServerMonitor:
    """Sample waiting packets/bytes for each observed scheduler class.

    ``sizes`` and ``byte_sizes`` map class IDs to measurement lists. These IDs
    equal flow IDs under the default classifier. Optional service inclusion adds
    the current packet to its mapped class once; downstream retention (packets
    that a later stage is serving while the scheduler still holds their buffer
    place) is excluded.

        Parameters
        ----------
        env: simpy.Environment
            The simulation environment.
        server: SPServer, WFQServer, DRRServer, WRRServer, or VirtualClockServer
            The server object to be monitored.
        dist: function
            A no-parameter function returning finite intervals in seconds
            that round to at least one nanosecond.
        pkt_in_service_included: bool
            If True, monitor packets in service + in the queue;
            If False, only monitor packets in queue.

        Compatible servers expose the following measurement methods:

        packet_in_service() -> Packet | None: returns the packet in transmission

        byte_size(class_id) -> float: returns waiting bytes in a class

        size(class_id) -> int: returns waiting packets in a class

        all_flows() -> list: returns observed class IDs

        current_class: the class assigned on admission. Older servers can
        provide flow_classes(packet) or use packet.flow_id.
    """

    def __init__(
        self,
        env: simpy.Environment,
        server: Any,
        dist: Callable[[], float],
        pkt_in_service_included: bool = False,
    ) -> None:
        # What to watch, how often, and what to count.
        self.server = server
        self.env = env
        self.dist = dist
        self.pkt_in_service_included = pkt_in_service_included

        # The samples: class ID to a list, one entry per sample, in packets and
        # in bytes.
        self.sizes = dd(list)
        self.byte_sizes = dd(list)

        self.action = env.process(self.run())

    def run(self) -> Generator[simpy.Event]:
        """Sample after deliveries and service choices at each instant."""
        while True:
            # Draw the next interval and turn it into whole nanoseconds.
            interval = self.dist()
            delay = to_ns(interval) if isfinite(interval) else 0
            if delay <= 0:
                raise ValueError(
                    "Sampling interval must be positive and finite and round to "
                    "at least one nanosecond."
                )

            # Wake up in a phase after the choices of that nanosecond.
            yield ScheduledEvent(self.env, to_ns(self.env.now) + delay, AFTER_SERVICE)

            # Find the packet on the link and the class it belongs to.
            current = self.server.packet_in_service() if self.pkt_in_service_included else None
            if current is not None:
                if hasattr(self.server, "current_class"):
                    service_class = self.server.current_class
                elif callable(getattr(self.server, "flow_classes", None)):
                    service_class = self.server.flow_classes(current)
                else:
                    service_class = current.flow_id

            # Record one sample for every class seen so far.
            for class_id in self.server.all_flows():
                total = self.server.size(class_id)
                total_bytes = self.server.byte_size(class_id)
                if current is not None and service_class == class_id:
                    total += 1
                    total_bytes += current.size

                self.sizes[class_id].append(total)
                self.byte_sizes[class_id].append(total_bytes)
