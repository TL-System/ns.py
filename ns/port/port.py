"""A tail-drop FIFO with one delivery event per transmission.

A port is the sending side of a link. Packets wait in line, and each one takes
some time to be put onto the link bit by bit (its serialization time). "FIFO"
means first in, first out. "Tail drop" means that a packet is thrown away if it
arrives when there is no room for it.

The queue never reorders packets, so the port knows when a packet will finish
sending as soon as it admits it. It therefore schedules a single event per
packet, instead of running a process that waits for one transmission after
another.

Two classes follow. `PortStats` only keeps the books of a buffer: what is
inside, and what was received and dropped. `Port` is the FIFO built on it.
"""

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
    """FIFO of (delivery nanosecond, packet) pairs for ports and wires.

    The number is when the owner is done with the packet: a port stores the end
    of serialization, a wire the arrival at the far end.
    """

    @property
    def items(self) -> list[Packet]:
        # The same view that a SimPy store offers, without the times.
        return [packet for _, packet in self]


class PortStats(Occupancy):
    """Resident capacity and counters shared by FIFOs and scheduled outputs.

    A packet is "resident" from the moment it is admitted until it gives up its
    place in the buffer. `Occupancy` counts the resident packets and bytes.

    A `Port` inherits from this class. A switch output that has a scheduler also
    uses a plain `PortStats` as the buffer in front of that scheduler.
    """

    # These class defaults describe a plain PortStats, which sends nothing
    # itself. The scheduler owns service. Its resident counts include that
    # packet, so there is nothing here for a monitor to subtract.
    busy = busy_packet_size = 0

    # A packet stays counted until the scheduler, or a later stage, releases it.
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

        # Where packets go next. `_scheduler` remembers the first value, so that
        # `put` can tell whether someone has placed another stage in between.
        self.out = self._scheduler = out

        # Packets that still hold their place here while a later stage has them.
        self._retained: RetainedStore | None = RetainedStore()

        # Buffer limit in packets, or in bytes if `limit_bytes`. None: no limit.
        self.qlimit = qlimit
        self.limit_bytes = False

        # A second limit, on packets that have not yet started service. Zero
        # means no limit. `_waiting` is that count, kept only if there is one.
        self.waiting_limit = self._waiting = 0

        # The name under which arrival times are written into each packet.
        self.element_id = element_id
        self.debug = debug

        # Orders this port's events among others at the same nanosecond.
        self.origin = origin or Origin()

        # Every arrival counts as received, including the dropped ones.
        self.packets_received = self.packets_dropped = 0

        # One already finished event, returned for every admitted packet, so a
        # sending process can `yield` it and carry on at once.
        self._accepted = processed(env)

    @property
    def _packets_removed(self) -> int:
        """Admitted packets that have since given up their place."""
        return self.packets_received - self.packets_dropped - self.packet_count

    def put(self, packet: Packet) -> simpy.Event | None:
        """Admit to a scheduled output, whose scheduler normally counts for us.

        A stage placed before the scheduler shares this buffer: each packet
        keeps its place here until the last stage releases it.

        Returns None if the packet is dropped.
        """
        # Usual wiring: `out` is the scheduler, which admits and counts itself.
        if self.out is self._scheduler:
            return self.out.put(packet)

        # Another stage comes first, so the counting must happen here. Stop the
        # scheduler from counting the same packets a second time.
        self._scheduler.resident = None

        if not self.accepts(packet, to_ns(self.env.now)):
            # A link with credits must not lose packets: this raises for one.
            refuse_loss(packet)
            return None

        # Take up a place in the buffer and keep hold of the packet.
        self.admit(packet.size)
        assert self._retained is not None
        self._retained.put(packet)

        # Pass the packet on, along with the means to release its place later.
        self.out.put(
            packet,
            upstream_update=self.update,
            upstream_store=self._retained,
        )

        return self._accepted

    def update(self, packet: Packet) -> None:
        """Account for a packet removed from the retained store downstream.

        The later stage first takes the packet out of the store, then calls this
        to free its place in the counts.
        """
        self.depart(packet.size, to_ns(self.env.now))

    def _drop(self, depth: float, increment: float) -> bool:
        """Say whether either limit leaves no room for an arrival.

        `depth` is what the buffer holds and `increment` what the packet adds,
        both in bytes if `limit_bytes` and in packets otherwise.
        """
        # The waiting limit always counts packets, whatever `qlimit` counts.
        if self.waiting_limit and self._waiting >= self.waiting_limit:
            return True

        # A packet that fills the buffer exactly still fits.
        return self.qlimit is not None and depth + increment > self.qlimit

    def accepts(self, packet: Packet, now: int) -> bool:
        """Check capacity before any other policy can mark or queue a packet.

        `now` is in nanoseconds. This counts the arrival and any drop, but the
        caller must still call `admit` for an accepted packet.
        """
        # Record the arrival, even if the packet turns out not to fit.
        self.packets_received += 1
        if self.element_id is not None:
            packet.perhop_time[self.element_id] = self.env.now

        # Measure the buffer as this packet finds it. A packet that departs in
        # this very nanosecond still counts, so the outcome does not depend on
        # which of the two events happens to run first.
        packets = self.packets_for_arrival(now)

        # Apply the limits in the unit that `qlimit` uses.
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
    """A FIFO packet departs at max(now, previous departure) + 8 * size / rate.

    Size is in bytes and rate in bits/s, so 8 * size is the number of bits. The
    rate is read on admission, and each transmission is rounded up to a whole
    nanosecond. Rate zero skips service, so switch to it only while idle.

    Set delay in seconds before the first packet. The port reads `out` at
    arrival, one delay after departure. A tap between port and link needs a
    Wire.

    qlimit bounds resident packets (bytes if limit_bytes), including service,
    downstream retention and departures at this instant. None is unlimited.
    With zero_downstream_buffer the downstream element releases each packet.

    waiting_limit follows Days, a simulator written in Rust: it counts packets
    starting service at or after now, even at an idle port. Zero means unlimited
    for waiting_limit and empty for qlimit.

    The two limits differ when one packet arrives just as another departs. The
    departing packet still occupies buffer space for qlimit. It does not count
    for waiting_limit, because it started service earlier. The packet that is
    next in line starts now, and so does count.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    rate: float
        link rate in bits/s. Zero means that sending takes no time.
    qlimit: int or None
        buffer limit in packets, or in bytes if limit_bytes. Defaults to None,
        which is unlimited.
    limit_bytes: bool
        whether qlimit counts bytes. Defaults to False.
    zero_downstream_buffer: bool
        whether packets keep their place here until a later stage releases
        them, so that several stages share this one buffer. Defaults to False.
    element_id: int, str or None
        if given, the arrival time in seconds is recorded in
        packet.perhop_time under this key. Defaults to None.
    debug: bool
        whether to print drops and queue lengths. Defaults to False.
    origin: Origin or None
        orders events at the same nanosecond. Defaults to None, which creates
        a new one.
    waiting_limit: int or None
        limit in packets on those not yet in service. Defaults to None, which,
        like zero, is unlimited.
    delay: float
        propagation delay of the link in seconds. Defaults to 0.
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

        # The link: bits per second, and seconds of propagation.
        self.rate = rate
        self.delay = delay

        # Reuse the bound callback for every arrival.
        self._delivery = self._deliver

        # The two buffer limits.
        self.limit_bytes = limit_bytes
        self.waiting_limit = 0 if waiting_limit is None else waiting_limit
        if self.waiting_limit < 0:
            raise ValueError("waiting_limit must be nonnegative.")

        # The nanosecond at which `_waiting` was last recounted.
        self._instant: int | None = None

        # Packets in line or in service, each with the nanosecond at which its
        # serialization ends.
        self._queue = Transmissions()

        # Whether a later stage, rather than this port, frees each place.
        self.zero_downstream_buffer = zero_downstream_buffer

    @property
    def zero_downstream_buffer(self) -> bool:
        """Whether packets keep their place until the next stage releases them.

        This lets a chain of components share one buffer, this port's. It can be
        changed only while the port holds no packets.
        """
        return self._retained is not None

    @zero_downstream_buffer.setter
    def zero_downstream_buffer(self, shared: bool) -> None:
        # Changing the rule midway would leave some packets never released.
        if self.packet_count:
            raise ValueError("Set zero_downstream_buffer while the port is empty.")

        self._retained = RetainedStore() if shared else None

    # With a delay, no event marks the end of a transmission. The properties
    # below therefore call `_advance` first, to bring the books up to date.

    @property
    def store(self) -> RetainedStore | Transmissions:
        """The packets held here. Its `items` lists them, oldest first."""
        self._advance(to_ns(self.env.now))

        # A shared buffer also holds packets that have been sent but not yet
        # released. Otherwise the transmission queue is all there is.
        return self._retained if self._retained is not None else self._queue

    @property
    def packet_count(self) -> int:
        """How many packets are resident."""
        self._advance(to_ns(self.env.now))
        return self._packets

    @property
    def byte_size(self) -> float:
        """How many bytes are resident."""
        self._advance(to_ns(self.env.now))
        return self._bytes

    @property
    def busy(self) -> int:
        """1 if the port has a packet to send or is sending one, else 0."""
        self._advance(to_ns(self.env.now))
        return int(bool(self._queue))

    @property
    def busy_packet_size(self) -> float:
        """Bytes of the packet in service, or 0 if the port is idle."""
        return self._queue[0][1].size if self.busy else 0

    def _advance(self, now: int) -> None:
        """Bring the port's books up to the nanosecond `now`.

        With propagation, service ends without a separate event. The port's one
        event per packet fires later, when the packet reaches the far end. So
        finished transmissions are removed here, whenever somebody is about to
        look at the counts. A transmission ending exactly at `now` has ended.

        With a waiting limit, this also recounts the waiting packets, once per
        nanosecond.
        """
        queue = self._queue

        # Retire the transmissions that are over, noting how many ended just now.
        # Without a delay this loop does nothing: `_deliver` retires them.
        tied = 0
        while self.delay and queue and queue[0][0] <= now:
            end, packet = queue.popleft()
            tied += end == now

            # Date the departure at `end`, which may be earlier than `now`. A
            # shared buffer keeps the place until a later stage releases it.
            if self._retained is None:
                self.depart(packet.size, end)

        # Count the waiting packets at the first look in a new nanosecond. Later
        # arrivals in the same nanosecond just add to the count (see `put`), so
        # it covers all packets that start service now or later.
        if self.waiting_limit and now != self._instant:
            self._instant = now

            # Of the packets that were here before this instant, only the head
            # started service earlier. It is still in the queue, or it has just
            # been retired above and `tied` accounts for it.
            self._waiting = max(0, len(queue) + tied - 1)

    def put(self, packet: Packet) -> simpy.Event | None:
        """Admit and schedule one delivery, or return None on a drop."""
        now = to_ns(self.env.now)
        delay = self.delay

        # The admission test reads the counts directly, so update them first.
        # Without a delay or a waiting limit they are already current.
        if self.waiting_limit or delay:
            self._advance(now)

        if not self.accepts(packet, now):
            return None

        # Take up a place in the buffer.
        self.admit(packet.size)
        if self._retained is not None:
            self._retained.put(packet)

        # The packet counts as waiting for the rest of this nanosecond, even if
        # it starts service right away.
        if self.waiting_limit:
            self._waiting += 1

        rate = self.rate
        if rate or delay:
            queue = self._queue

            # Service starts when both the packet and the link are ready: now,
            # or when the packet ahead has been sent.
            start = queue[-1][0] if queue else now

            # Convert packet bytes to link bits and round each service up to ns,
            # as Days does. With rate zero, sending takes no time.
            end = start + serialization_ns(packet.size, rate) if rate else now
            item = end, packet
            queue.append(item)

            # The one event covers both sending and propagation. Its key is
            # drawn now, which fixes its place among events of the same instant.
            arrival = end + max(0, to_ns(delay)) if delay else end
            call_at(self.env, arrival, self._delivery, item, key=self.origin.draw())
        else:
            # Nothing to wait for: hand the packet over before returning.
            self._deliver((now, packet), inline=True)

        return self._accepted

    def _deliver(self, transmission: tuple[int, Packet], inline: bool = False) -> None:
        """Hand a packet to `out`, at the end of its transmission and delay.

        `inline` marks a packet that `put` hands over at once, without ever
        putting it into the transmission queue.
        """
        end, packet = transmission
        retained = self._retained

        if self.delay:
            # `_advance` does the bookkeeping. Note when the packet left the
            # port and entered the link, as a Wire would.
            packet.current_time = seconds(end)
        else:
            # Without a delay, this event is also the end of the transmission.
            if not inline:
                # Recount the waiting packets while this one is still at the
                # head of the queue, which is what the count assumes.
                if self.waiting_limit:
                    self._advance(end)
                self._queue.popleft()

            # Free the place before `out.put`, which may send a packet back here.
            if retained is None:
                self.depart(packet.size, end)

        # Sharing can be enabled while an earlier packet is still in flight. Such
        # a packet is not in the store, and has already given up its place.
        if retained is None or (self.delay and packet not in retained.items):
            self.out.put(packet)
        else:
            # The next stage releases the place when it is done with the packet.
            self.out.put(packet, upstream_update=self.update, upstream_store=retained)
