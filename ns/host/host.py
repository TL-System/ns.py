"""A network card shared by the flows of one host."""

from collections import Counter
from collections.abc import Hashable
from heapq import heapify, heappop, heappush
from itertools import count
from typing import Any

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


class Host:
    """Connect local senders and receivers to one link of `rate` bits/s.

    Register each endpoint by flow ID in ``senders`` or ``receivers``. Connect
    their outputs, including the output of a receiver sending ACKs, to
    ``host.tx``. Connect ``host.out`` to the wire. Incoming packets go to
    ``host.put``. Flow IDs must be sortable to break ties in the transmit queue.

    Each transmission gets a unique ``uid`` without changing the sender's
    ``packet_id``. IDs start at zero locally. With numbered origins, give every
    host the same process_count (hosts plus switch ports) to interleave their
    IDs as in Days' executor/src/event.rs.

    A PFC receiver can pause the card by flow ID. Pass the same pfc option
    here if it assigns a separate priority. With credit, the first packet
    must fit in the available units before any packet can leave.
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
        if flow in self.receivers:
            self.receivers[flow].put(packet)
        else:
            self.senders[flow].put(packet)


type _Entry = tuple[int, int, Hashable, int, Packet]


class _TransmitQueue:
    """Hold outgoing packets until the card can start another transmission."""

    def __init__(self, host: Host) -> None:
        self.host = host
        self._waiting: list[_Entry] = []
        self._free_ns = 0
        self._accepted = processed(host.env)
        self._choice: ScheduledEvent | None = None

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
        if credit or (self._choice is None and self._open(packet)):
            self.reconsider()
        return self._accepted

    def _open(self, packet: Packet) -> bool:
        host = self.host
        if not host._paused:
            return True
        priority = packet.flow_id
        if host.pfc and host.pfc.priority:
            priority = host.pfc.priority(packet)
        return priority not in host._paused

    def _head(self) -> _Entry | None:
        head = self._waiting[0]
        if self._open(head[-1]):
            return head
        # Skip paused priorities without changing their original queue order.
        return min((row for row in self._waiting if self._open(row[-1])), default=None)

    def reconsider(self) -> None:
        """Keep one pending choice exactly when a queued packet can start."""
        if not self._waiting:
            return
        host = self.host
        head = self._head()
        if head is None or (
            host.credit and host.credit.units(head[-1].size) > host.available_credits
        ):
            if self._choice is not None:
                self._choice.cancel()
                self._choice = None
        elif self._choice is None:
            start = max(to_ns(host.env.now), self._free_ns)
            self._choice = call_at(
                host.env, start, self._serve, start, SERVICE, host.origin.draw()
            )

    def _serve(self, start: int) -> None:
        """Wait for arrivals and timers, then spend credit only on the winner."""
        host = self.host
        self._choice = None
        head = self._head()
        assert head is not None
        if head is self._waiting[0]:
            heappop(self._waiting)
        else:
            self._waiting.remove(head)
            heapify(self._waiting)
        packet = head[-1]
        if host.credit:
            host.available_credits -= host.credit.units(packet.size)
        setattr(packet, "upstream", host)
        # Convert packet bytes to link bits and round up for each transmission.
        self._free_ns = start + serialization_ns(packet.size, host.rate)
        call_at(host.env, self._free_ns, host.out.put, packet, key=host.origin.draw())
        if self._waiting:
            self.reconsider()
