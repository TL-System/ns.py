"""A tail-drop FIFO with one delivery event per transmission."""

from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.port.wire import Transmissions, Wire
from ns.scheduler.credit import refuse_loss
from ns.utils.occupancy import Occupancy
from ns.utils.retained_store import RetainedStore
from ns.utils.schedule import Origin, call_at, processed, serialization_ns, to_ns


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
    """Serialize at the arrival's rate in bits/s, after the previous packet.

    A fixed, lossless wire can be scheduled at admission. Other outputs are
    read at departure. Rate zero delivers inline, so switch to it only when
    idle. An element_id records entry times in packet.perhop_time.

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
        self.zero_downstream_buffer = zero_downstream_buffer
        self.waiting_limit = 0 if waiting_limit is None else waiting_limit
        if self.waiting_limit < 0:
            raise ValueError("waiting_limit must be nonnegative.")
        self._instant: int | None = None
        self._queue = Transmissions()
        self._retained = RetainedStore() if zero_downstream_buffer else None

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

    def _advance(self, now: int, *, admission: bool = False) -> None:
        """Keep tied departures through admission so byte sums use FIFO order."""
        queue = self._queue
        tied = 0
        while queue:
            end, packet, event = queue[0]
            if end >= now:
                if admission or end > now or event is not None and not event.processed:
                    break
                tied += 1
            queue.popleft()
            if self._retained is None:
                self.depart(packet.size, end)
                if len(queue) == 1:  # Clear fractional residue before the last service.
                    self._bytes = float(queue[0][1].size)
        if self.waiting_limit and now != self._instant:
            self._instant = now
            # Only a head that started before now is already in service.
            self._waiting = max(0, len(queue) + tied - 1)

    def put(self, packet: Packet) -> simpy.Event | None:
        """Admit and schedule one delivery, or return None on a drop."""
        now = to_ns(self.env.now)
        self._advance(now, admission=True)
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
            out = self.out
            if (type(out) is Wire and not callable(out.delay_dist)
                    and out.loss_dist is None and self._retained is None):
                out.propagate(packet, end, self.origin)
                event = None
            else:
                event = call_at(
                    self.env, end, self._deliver, packet, key=self.origin.draw()
                )
            self._queue.append((end, packet, event))
        else:
            if self._retained is None:
                self.depart(packet.size, now)
            self._deliver(packet)
        return self._accepted

    def _deliver(self, packet: Packet) -> None:
        """Forward at the end of serialization, or inline at rate zero."""
        store = self._retained
        if store is None:
            self.out.put(packet)
        else:
            self.out.put(packet, upstream_update=self.update, upstream_store=store)
