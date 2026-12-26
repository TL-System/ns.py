"""A network card shared by the flows of one host."""

from collections.abc import Hashable
from heapq import heappop, heappush
from itertools import count
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.utils.schedule import (
    SERVICE,
    Origin,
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
    """

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
        *,
        origin: Origin | None = None,
        process_count: int | None = None,
    ) -> None:
        if rate <= 0:
            raise ValueError("Host rate must be positive.")
        self.env = env
        self.rate = rate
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

    def put(self, packet: Packet) -> None:
        """Deliver data to its receiver or feedback to the original sender."""
        flow = packet.flow_id
        if flow in self.receivers:
            self.receivers[flow].put(packet)
        else:
            self.senders[flow].put(packet)


class _TransmitQueue:
    """Hold outgoing packets until the card can start another transmission."""

    def __init__(self, host: Host) -> None:
        self.host = host
        self._waiting: list[tuple[int, Hashable, int, Packet]] = []
        self._free_ns = 0
        self._accepted = processed(host.env)

    def assign_uid(self, packet: Packet) -> int:
        """Number an attempt once, even if a source tap sees it first."""
        if packet.uid is None:
            packet.uid = self.host.next_packet_id()
        return packet.uid

    def put(self, packet: Packet) -> simpy.Event:
        """Join the queue at the current time, even if echoing an old timestamp."""
        now = to_ns(self.host.env.now)
        # Data and TCP ACKs share a rank in Days' scalar/source.rs.
        heappush(self._waiting, (now, packet.flow_id, self.assign_uid(packet), packet))
        if len(self._waiting) == 1:
            self._request_service(max(now, self._free_ns))
        return self._accepted

    def _request_service(self, start: int) -> None:
        # Only one choice is pending. Arrivals and timers at start get a say.
        host = self.host
        call_at(host.env, start, self._serve, start, SERVICE, host.origin.draw())

    def _serve(self, start: int) -> None:
        host = self.host
        _, _, _, packet = heappop(self._waiting)
        # Convert packet bytes to link bits and round up for each transmission.
        self._free_ns = start + serialization_ns(packet.size, host.rate)
        call_at(host.env, self._free_ns, host.out.put, packet, key=host.origin.draw())
        if self._waiting:
            self._request_service(self._free_ns)
