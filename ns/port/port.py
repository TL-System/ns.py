"""A tail-drop FIFO with one delivery event per transmission."""

from collections import deque
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.utils.occupancy import Occupancy
from ns.utils.retained_store import RetainedStore
from ns.utils.schedule import Origin, call_at, processed, serialization_ns, to_ns


class _Transmissions(deque[tuple[int, Packet]]):
    """Pending FIFO departures, with a packet view for store.items readers."""

    @property
    def items(self) -> list[Packet]:
        return [packet for _, packet in self]


class Port:
    """Serialize packets in FIFO order, reading rate on arrival and out on delivery.

    Rate is in bits/s. Zero hands the packet over inside put(), without an event.
    The optional origin orders simultaneous deliveries. Share it with the wire
    that follows this port. An element_id records entry times in packet.perhop_time.

    qlimit bounds resident packets (bytes if limit_bytes), including service
    and packets departing at this instant. An exact fit is accepted, None is
    unlimited and zero admits nothing. With zero_downstream_buffer the port
    retains ownership until the downstream element releases the packet.

    waiting_limit is Days' limit on packets whose service starts at or after
    this instant, even at an idle port. Zero or None means unlimited here.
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
        self.packets_received = self.packets_dropped = 0
        self._occupancy = Occupancy()
        self._accepted = processed(env)
        self._starts: deque[int] = deque()
        self._end = 0
        self.downstream_store = _Transmissions()
        self._retained = RetainedStore() if zero_downstream_buffer else None
        self.store = self._retained or self.downstream_store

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
        queue = self.downstream_store
        return int(bool(queue) and queue[0][0] > to_ns(self.env.now))

    @property
    def busy_packet_size(self) -> float:
        return self.downstream_store[0][1].size if self.busy else 0

    def update(self, packet: Packet) -> None:
        """Account for a packet removed from the retained store downstream."""
        self._occupancy.depart(packet.size, to_ns(self.env.now))

    def _drop(self, depth: float, increment: float) -> bool:
        return (
            self.qlimit is not None and depth + increment > self.qlimit
            or self.waiting_limit > 0 and len(self._starts) >= self.waiting_limit
        )

    def put(self, packet: Packet) -> simpy.Event | None:
        """Admit and schedule one departure, or return None on a drop."""
        self.packets_received += 1
        now = to_ns(self.env.now)
        if self.element_id is not None:
            packet.perhop_time[self.element_id] = self.env.now

        while self._starts and self._starts[0] < now:
            self._starts.popleft()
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
        start = max(now, self._end) if self.rate else now
        if self.waiting_limit:
            self._starts.append(start)
        if self.rate:
            # Convert packet bytes to link bits and round each service up to ns.
            self._end = start + serialization_ns(packet.size, self.rate)
            self.downstream_store.append((self._end, packet))
            call_at(
                self.env, self._end, self._deliver, self._end, key=self.origin.draw()
            )
        else:
            self._forward(packet, now)
        return self._accepted

    def _deliver(self, now: int) -> None:
        _, packet = self.downstream_store.popleft()
        self._forward(packet, now)

    def _forward(self, packet: Packet, now: int) -> None:
        # Finish local service before out.put() can re-enter this port.
        if self._retained is not None:
            self.out.put(packet, upstream_update=self.update, upstream_store=self.store)
        else:
            self._occupancy.depart(packet.size, now)
            self.out.put(packet)
