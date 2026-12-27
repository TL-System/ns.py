"""A network card shared by the flows of one host."""

from bisect import bisect_left
from collections import Counter
from collections.abc import Hashable
from heapq import heapify, heappop, heappush
from itertools import count
from operator import attrgetter
from typing import TYPE_CHECKING, Any

import simpy

from ns.packet.packet import Packet
from ns.scheduler.credit import Credit
from ns.scheduler.pfc import PFC
from ns.utils.schedule import (
    SERVICE,
    Origin,
    ScheduledEvent,
    call_at,
    processed,
    serialization_ns,
    to_ns,
)

if TYPE_CHECKING:
    from ns.packet.roce_generator import RoCEPacketGenerator


class Host:
    """Connect local senders and receivers to one link of `rate` bits/s.

    Register each endpoint by flow ID in ``senders`` or ``receivers``. Connect
    their outputs, including a receiver's replies, to ``host.tx``. A RoCE
    sender registers for turns instead and builds a frame only when chosen.
    Connect ``host.out`` to the wire. Incoming packets go to
    ``host.put``. Flow IDs must be sortable to break ties in the transmit queue.

    Each transmission gets a unique ``uid`` without changing the sender's
    ``packet_id``. IDs start at zero locally. With numbered origins, give every
    host the same process_count (hosts plus switch ports) to interleave their
    IDs as in Days' executor/src/event.rs.

    A PFC receiver can pause the card by flow ID. For a custom priority,
    pass the same pfc option here and give each RoCE sender its data priority.
    With credits, the chosen frame must fit before any packet can leave.
    """

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
        *,
        origin: Origin | None = None,
        process_count: int | None = None,
        pfc: PFC | None = None,
        credit: Credit | None = None,
    ) -> None:
        if rate <= 0:
            raise ValueError("Host rate must be positive.")
        if pfc is not None and credit is not None:
            raise ValueError("Choose either PFC or credits for flow control.")
        self.env = env
        self.rate = rate
        self.pfc = pfc
        self._paused: Counter[Hashable] = Counter()
        self.credit = credit
        self.available_credits = credit.initial_credits if credit else 0
        self.origin = origin if origin is not None else Origin()
        self._ids = count()
        if process_count is not None:
            if not 0 <= self.origin.number < process_count:
                raise ValueError("Host number must be in range(process_count).")
            self._ids = count(self.origin.number, process_count)

        self.senders: dict[Hashable, Any] = {}
        self.receivers: dict[Hashable, Any] = {}
        self.switch_hops: dict[Hashable, int] = {}  # INT space on routed flows.
        self.tx = _TransmitQueue(self)
        self.out: Any = None

    def next_packet_id(self) -> int:
        """Reserve a transmission ID. Assign it to packet.uid before enqueueing."""
        return next(self._ids)

    def pause(self, cls: Hashable) -> None:
        """Hold a priority from the next service decision onward."""
        self._paused[cls] += 1
        self.tx.reconsider()

    def resume(self, cls: Hashable) -> None:
        """Lift one hold, allowing service once every receiver has resumed."""
        if self._paused[cls] > 1:
            self._paused[cls] -= 1
        elif self._paused.pop(cls, 0):
            self.tx.reconsider()

    def refund(self, units: int) -> None:
        """Return receive space and retry the head of the queue."""
        if self.credit is None:
            raise ValueError("This link has no credits.")
        self.available_credits = self.credit.refund(self.available_credits, units)
        self.tx.reconsider()

    def put(self, packet: Packet) -> None:
        """Deliver data to its receiver or feedback to the original sender."""
        flow = packet.flow_id
        endpoint = self.receivers.get(flow)
        if endpoint is None:
            endpoint = self.senders.get(flow)
        if endpoint is None:
            raise ValueError(
                f"No receiver or sender registered for flow {flow!r}. "
                "Pass sink= to the source or register the sink in host.receivers."
            )
        endpoint.put(packet)


type _Entry = tuple[int, int, Hashable, int, Packet]


class _TransmitQueue:
    """Serve RoCE feedback first, then senders and the queued traffic in turn."""

    def __init__(self, host: Host) -> None:
        self.host = host
        self._waiting: list[_Entry] = []
        self._places = count()
        self._ready: list[RoCEPacketGenerator] = []  # In registration order.
        self._next = 0
        self._free_ns = 0
        self._accepted = processed(host.env)
        self._choice: ScheduledEvent | None = None

    def register(self, sender: RoCEPacketGenerator) -> int:
        """Give a sender its permanent place in the host's generator order."""
        credit = self.host.credit
        if credit and credit.units(sender.frame_bytes) > credit.initial_credits:
            raise ValueError("Even the initial credits cannot cover this frame.")
        return next(self._places)

    def set_waiting(self, sender: RoCEPacketGenerator) -> None:
        """Update the round only when a sender joins or leaves it."""
        index = bisect_left(self._ready, sender.place, key=attrgetter("place"))
        if sender.waiting:
            self._ready.insert(index, sender)
        else:
            self._ready.pop(index)

    def assign_uid(self, packet: Packet) -> int:
        """Number an attempt once, even if a source tap sees it first."""
        if packet.uid is None:
            packet.uid = self.host.next_packet_id()
        return packet.uid

    def put(self, packet: Packet) -> simpy.Event:
        """Join the queue at the current time, even if echoing an old timestamp."""
        host = self.host
        credit = host.credit
        if credit and credit.units(packet.size) > credit.initial_credits:
            raise ValueError("Even the initial credits cannot cover this packet.")
        now = to_ns(host.env.now)
        # Only RoCE feedback goes before data and TCP ACKs (Days' scalar/source.rs).
        rank = 0 if packet.is_roce_control else 1
        entry = (rank, now, packet.flow_id, self.assign_uid(packet), packet)
        heappush(self._waiting, entry)
        if credit:
            self.reconsider()
        elif self._choice is None and (not host._paused or self._open(packet)):
            # This packet alone guarantees there is work for the card.
            self._schedule(now)
        return self._accepted

    def _open(self, packet: Packet) -> bool:
        host = self.host
        priority = packet.flow_id
        if host.pfc and host.pfc.priority:
            priority = host.pfc.priority(packet)
        return priority not in host._paused

    def _choose(self) -> int | _Entry | None:
        """Preview an index in the ready list or the first eligible queued packet."""
        head = self._waiting[0] if self._waiting else None
        if head is not None and self.host._paused and not self._open(head[4]):
            # Skip paused priorities without changing their original queue order.
            head = min(
                (row for row in self._waiting if self._open(row[4])), default=None
            )
        if not self._ready or (head is not None and head[0] == 0):
            return head
        # The shared queue takes the last place in the round (Days' card.rs).
        start = bisect_left(self._ready, self._next, key=attrgetter("place"))
        count = len(self._ready)
        for offset in range(count + 1):
            index = (start + offset) % (count + 1)
            if index == count:
                if head is not None:
                    return head
            elif self._ready[index].priority not in self.host._paused:
                return index
        return None

    def reconsider(self) -> None:
        """Keep one service event only if the winner has enough credit."""
        host = self.host
        if host.credit or host._paused:
            choice = self._choose()
            eligible = choice is not None
            if host.credit and choice is not None:
                if isinstance(choice, tuple):
                    size = choice[4].size
                else:
                    size = self._ready[choice].frame_bytes
                # Each whole credit covers unit_bytes of this frame.
                eligible = size <= host.available_credits * host.credit.unit_bytes
        else:
            # Everyone can send. Choose just once, after all arrivals and timers.
            eligible = bool(self._ready or self._waiting)
        if not eligible:
            if self._choice is not None:
                self._choice.cancel()
                self._choice = None
        elif self._choice is None:
            self._schedule(to_ns(host.env.now))

    def _schedule(self, now: int) -> None:
        """The card can start once the current frame clears the link."""
        host = self.host
        start = max(now, self._free_ns)
        self._choice = call_at(
            host.env, start, self._serve, start, SERVICE, host.origin.draw()
        )

    def _serve(self, start: int) -> None:
        """Wait for arrivals and timers, then spend credit only on the winner."""
        host = self.host
        self._choice = None
        choice = self._choose() if self._ready or host._paused else self._waiting[0]
        assert choice is not None
        # Convert frame bytes to link bits and round up for each transmission.
        if isinstance(choice, tuple):
            if choice is self._waiting[0]:
                heappop(self._waiting)
            else:
                self._waiting.remove(choice)
                heapify(self._waiting)
            packet = choice[4]
            self._free_ns = start + serialization_ns(packet.size, host.rate)
            if choice[0] == 1:  # Feedback leaves the round where it was.
                self._next = 0
        else:
            sender = self._ready[choice]
            self._next = sender.place + 1
            self._free_ns = start + serialization_ns(sender.frame_bytes, host.rate)
            packet = sender.next_frame(self._free_ns)
        if host.credit:
            host.available_credits -= host.credit.units(packet.size)
        setattr(packet, "upstream", host)
        call_at(host.env, self._free_ns, host.out.put, packet, key=host.origin.draw())
        if self._waiting or self._ready:
            self.reconsider()
