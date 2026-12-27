"""A tail-drop FIFO with one delivery event per transmission."""

from collections import deque
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.scheduler.credit import refuse_loss
from ns.utils.occupancy import Occupancy
from ns.utils.retained_store import RetainedStore
from ns.utils.schedule import (
    Origin,
    call_at,
    processed,
    seconds,
    serialization_ns,
    to_ns,
)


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
        self,
        env: simpy.Environment,
        qlimit: int | None,
        element_id: int | str | None,
        debug: bool,
        origin: Origin | None = None,
        *,
        out: Any = None,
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
            packet,
            upstream_update=self.update,
            upstream_store=self._retained,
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
    """A FIFO packet departs at max(now, previous departure) + size / rate.
    Size is in bits and rate in bits/s, read on admission. Rate zero skips
    service, so switch to it only while idle. An element_id records entry
    times in packet.perhop_time.

    Set delay in seconds before the first packet. The port reads out at
    arrival, one delay after departure. A tap between port and link needs a Wire.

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
        delay: float = 0,
    ) -> None:
        super().__init__(env, qlimit, element_id, debug, origin)
        self.rate = rate
        self.delay = delay
        self._delivery = self._deliver  # Reuse the bound callback for every arrival.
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

    @property
    def store(self) -> RetainedStore | Transmissions:
        self._advance(to_ns(self.env.now))
        return self._retained if self._retained is not None else self._queue

    @property
    def packet_count(self) -> int:
        self._advance(to_ns(self.env.now))
        return self._packets

    @property
    def byte_size(self) -> float:
        self._advance(to_ns(self.env.now))
        return self._bytes

    @property
    def busy(self) -> int:
        self._advance(to_ns(self.env.now))
        return int(bool(self._queue))

    @property
    def busy_packet_size(self) -> float:
        return self._queue[0][1].size if self.busy else 0

    def _advance(self, now: int) -> None:
        """With propagation, service ends without a separate event."""
        queue = self._queue
        tied = 0
        while self.delay and queue and queue[0][0] <= now:
            end, packet = queue.popleft()
            tied += end == now
            if self._retained is None:
                self.depart(packet.size, end)
        if self.waiting_limit and now != self._instant:
            self._instant = now
            # Only the head before this instant started service earlier.
            self._waiting = max(0, len(queue) + tied - 1)

    def put(self, packet: Packet) -> simpy.Event | None:
        """Admit and schedule one delivery, or return None on a drop."""
        now = to_ns(self.env.now)
        delay = self.delay
        if self.waiting_limit or delay:
            self._advance(now)
        if not self.accepts(packet, now):
            return None
        self.admit(packet.size)
        if self._retained is not None:
            self._retained.put(packet)
        if self.waiting_limit:
            self._waiting += 1
        rate = self.rate
        if rate or delay:
            queue = self._queue
            start = queue[-1][0] if queue else now
            # Convert packet bytes to link bits and round each service up to ns.
            end = start + serialization_ns(packet.size, rate) if rate else now
            item = end, packet
            queue.append(item)
            arrival = end + max(0, to_ns(delay)) if delay else end
            call_at(self.env, arrival, self._delivery, item, key=self.origin.draw())
        else:
            self._deliver((now, packet), inline=True)
        return self._accepted

    def _deliver(self, transmission: tuple[int, Packet], inline: bool = False) -> None:
        end, packet = transmission
        retained = self._retained
        if self.delay:
            packet.current_time = seconds(end)
        else:
            if not inline:
                if self.waiting_limit:
                    self._advance(end)
                self._queue.popleft()
            if retained is None:
                self.depart(packet.size, end)
        # Sharing can be enabled while an earlier packet is still in flight.
        if retained is None or (self.delay and packet not in retained.items):
            self.out.put(packet)
        else:
            self.out.put(packet, upstream_update=self.update, upstream_store=retained)
