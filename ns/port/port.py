"""A tail-drop FIFO with one delivery event per transmission."""

from collections import deque
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.scheduler.credit import refuse_loss
from ns.utils.occupancy import Occupancy
from ns.utils.retained_store import RetainedStore
from ns.utils.schedule import Origin, call_at, processed, serialization_ns, to_ns


class Transmissions(deque[tuple[int, Packet]]):
    """FIFO of (delivery nanosecond, packet) pairs for ports and wires."""

    @property
    def items(self) -> list[Packet]:
        return [packet for _, packet in self]


class PortStats(Occupancy):
    """Resident capacity and counters shared by FIFOs and scheduled outputs."""

    # The scheduler owns service. Its resident counts include that packet.
    busy = busy_packet_size = 0
    zero_downstream_buffer = True

    def __init__(
        self, env: simpy.Environment, qlimit: int | None, element_id: int | str | None,
        debug: bool, origin: Origin | None = None, *, out: Any = None,
    ) -> None:
        super().__init__()
        self.env = env
        self.out = self._scheduler = out
        self._retained: RetainedStore | None = RetainedStore()
        self.qlimit = qlimit
        self.limit_bytes = False
        self.waiting_limit = self._waiting = 0
        self.element_id = element_id
        self.debug = debug
        self.origin = origin or Origin()
        self.packets_received = self.packets_dropped = 0
        self._accepted = processed(env)

    @property
    def _packets_removed(self) -> int:
        return self.packets_received - self.packets_dropped - self.packet_count

    def put(self, packet: Packet) -> simpy.Event | None:
        """Admit to a scheduled output, whose scheduler normally counts for us.

        A stage placed before the scheduler shares this buffer: each packet
        keeps its place here until the last stage releases it.
        """
        if self.out is self._scheduler:
            return self.out.put(packet)
        self._scheduler.resident = None
        if not self.accepts(packet, to_ns(self.env.now)):
            refuse_loss(packet)
            return None
        self.admit(packet.size)
        assert self._retained is not None
        self._retained.put(packet)
        self.out.put(
            packet, upstream_update=self.update, upstream_store=self._retained,
        )
        return self._accepted

    def update(self, packet: Packet) -> None:
        """Account for a packet removed from the retained store downstream."""
        self.depart(packet.size, to_ns(self.env.now))

    def _drop(self, depth: float, increment: float) -> bool:
        if self.waiting_limit and self._waiting >= self.waiting_limit:
            return True
        return self.qlimit is not None and depth + increment > self.qlimit

    def accepts(self, packet: Packet, now: int) -> bool:
        """Check capacity before any other policy can mark or queue a packet."""
        self.packets_received += 1
        if self.element_id is not None:
            packet.perhop_time[self.element_id] = self.env.now
        packets = self.packets_for_arrival(now)
        if self.limit_bytes:
            full = self._drop(self.bytes_for_arrival(now), packet.size)
        else:
            full = self._drop(packets, 1)
        if full:
            self.packets_dropped += 1
            if self.debug:
                print(f"Packet dropped: {packet}")
            return False

        if self.debug:
            print(f"Queue length at port: {packets} packets.")
        return True


class Port(PortStats):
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
        super().__init__(env, qlimit, element_id, debug, origin)
        self.rate = rate
        self.limit_bytes = limit_bytes
        self.waiting_limit = 0 if waiting_limit is None else waiting_limit
        if self.waiting_limit < 0:
            raise ValueError("waiting_limit must be nonnegative.")
        self._instant: int | None = None
        self._queue = Transmissions()
        self.zero_downstream_buffer = zero_downstream_buffer

    @property
    def zero_downstream_buffer(self) -> bool:
        """Whether packets keep their place until the next stage releases them."""
        return self._retained is not None

    @zero_downstream_buffer.setter
    def zero_downstream_buffer(self, shared: bool) -> None:
        if self.packet_count:
            raise ValueError("Set zero_downstream_buffer while the port is empty.")
        self._retained = RetainedStore() if shared else None
        self.store = self._queue if self._retained is None else self._retained

    @property
    def busy(self) -> int:
        return int(bool(self._queue))

    @property
    def busy_packet_size(self) -> float:
        return self._queue[0][1].size if self.busy else 0

    def _count_waiting(self, now: int) -> None:
        # At the first event of a new instant, only the head started earlier.
        # Every admission then counts through this instant, even a zero-time one.
        if now != self._instant:
            self._instant = now
            self._waiting = max(0, len(self._queue) - 1)

    def put(self, packet: Packet) -> simpy.Event | None:
        """Admit and schedule one departure, or return None on a drop."""
        now = to_ns(self.env.now)
        if self.waiting_limit:
            self._count_waiting(now)
        if not self.accepts(packet, now):
            return None
        self.admit(packet.size)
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
            self._deliver(now, packet)
        return self._accepted

    def _deliver(self, now: int, packet: Packet | None = None) -> None:
        """A rate-zero port delivers inline. Timed deliveries take the FIFO head."""
        if packet is None:
            if self.waiting_limit:
                self._count_waiting(now)
            _, packet = self._queue.popleft()
        # Finish local service before out.put() can re-enter this port.
        if self._retained is not None:
            self.out.put(packet, upstream_update=self.update, upstream_store=self.store)
        else:
            self.depart(packet.size, now)
            self.out.put(packet)
