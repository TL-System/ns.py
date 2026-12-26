"""A tail-drop FIFO with one delivery event per transmission."""

from collections import deque
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.utils.occupancy import Occupancy
from ns.utils.retained_store import RetainedStore
from ns.utils.schedule import Origin, call_at, processed, serialization_ns, to_ns


class Transmissions(deque[tuple[int, Packet]]):
    """FIFO of (delivery nanosecond, packet) pairs for ports and wires."""

    @property
    def items(self) -> list[Packet]:
        return [packet for _, packet in self]


class Port:
    """A FIFO packet's departure time is known when it arrives
    (``max(now, end of the previous service) + size / rate``).

    The formula uses size in bits and rate in bits/s. The port reads rate on
    arrival and out on delivery. At rate 0, put() delivers immediately.
    Set rate to 0 only while the port is idle, because later packets would
    overtake the queue. Share the port's origin with its wire to order ties.
    An element_id records entry times in packet.perhop_time.

    qlimit bounds resident packets (bytes if limit_bytes), including service,
    downstream retention and departures at this instant. None is unlimited.
    With zero_downstream_buffer the downstream element releases each packet.
    Days' waiting_limit counts packets starting service at or after now, even
    at an idle port. Zero means unlimited for waiting_limit and empty for qlimit.
    """

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
        qlimit: int | None = None,
        limit_bytes: bool = False,
        zero_downstream_buffer: bool = False,
        element_id: int | str | None = None,
        debug: bool = False,
        origin: Origin | None = None,
        waiting_limit: int | None = None,
    ) -> None:
        self.env = env
        self.rate = rate
        self.out: Any = None
        self.qlimit = qlimit
        self.limit_bytes = limit_bytes
        self.zero_downstream_buffer = zero_downstream_buffer
        self.element_id = element_id
        self.debug = debug
        self.origin = origin or Origin()
        self.waiting_limit = 0 if waiting_limit is None else waiting_limit
        if self.waiting_limit < 0:
            raise ValueError("waiting_limit must be nonnegative.")
        self.packets_received = self.packets_dropped = 0
        self._occupancy = Occupancy()
        self._accepted = processed(env)
        self._instant: int | None = None
        self._waiting = 0
        self._queue = Transmissions()
        self._retained = RetainedStore() if zero_downstream_buffer else None
        self.store = self._retained if self._retained is not None else self._queue

    @property
    def byte_size(self) -> float:
        return self._occupancy.bytes

    @property
    def packet_count(self) -> int:
        return self._occupancy.packets

    @property
    def _packets_removed(self) -> int:
        return self.packets_received - self.packets_dropped - self.packet_count

    @property
    def busy(self) -> int:
        return int(bool(self._queue))

    @property
    def busy_packet_size(self) -> float:
        return self._queue[0][1].size if self.busy else 0

    def update(self, packet: Packet) -> None:
        """Account for a packet removed from the retained store downstream."""
        self._occupancy.depart(packet.size, to_ns(self.env.now))

    def _count_waiting(self, now: int) -> None:
        # At the first event of a new instant, only the head started earlier.
        # Every admission then counts through this instant, even a zero-time one.
        if now != self._instant:
            self._instant = now
            self._waiting = max(0, len(self._queue) - 1)

    def _drop(self, depth: float, increment: float) -> bool:
        return (
            self.qlimit is not None and depth + increment > self.qlimit
            or self.waiting_limit > 0 and self._waiting >= self.waiting_limit
        )

    def put(self, packet: Packet) -> simpy.Event | None:
        """Admit and schedule one departure, or return None on a drop."""
        self.packets_received += 1
        now = to_ns(self.env.now)
        if self.element_id is not None:
            packet.perhop_time[self.element_id] = self.env.now

        if self.waiting_limit:
            self._count_waiting(now)
        packets, size = self._occupancy.for_arrival(now)
        depth, increment = (size, packet.size) if self.limit_bytes else (packets, 1)
        if self._drop(depth, increment):
            self.packets_dropped += 1
            if self.debug:
                print(f"Packet dropped: {packet}")
            return None

        if self.debug:
            print(f"Queue length at port: {packets} packets.")
        self._occupancy.admit(packet.size)
        if self._retained is not None:
            self._retained.put(packet)
        if self.waiting_limit:
            self._waiting += 1
        if self.rate:
            start = self._queue[-1][0] if self._queue else now
            # Convert packet bytes to link bits and round each service up to ns.
            end = start + serialization_ns(packet.size, self.rate)
            self._queue.append((end, packet))
            call_at(self.env, end, self._deliver, end, key=self.origin.draw())
        else:
            self._forward(packet, now)
        return self._accepted

    def _deliver(self, now: int) -> None:
        if self.waiting_limit:
            self._count_waiting(now)
        _, packet = self._queue.popleft()
        self._forward(packet, now)

    def _forward(self, packet: Packet, now: int) -> None:
        # Finish local service before out.put() can re-enter this port.
        if self._retained is not None:
            self.out.put(packet, upstream_update=self.update, upstream_store=self.store)
        else:
            self._occupancy.depart(packet.size, now)
            self.out.put(packet)
