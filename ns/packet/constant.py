"""A constant packet distribution on a host's nanosecond clock."""

from collections.abc import Generator, Hashable
from typing import Any

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.utils.schedule import ARRIVAL, ScheduledEvent, to_ns


class ConstantSource:
    """Send fixed-size packets at a fixed interval in seconds.

    The first packet is due after initial_delay. Stop before the absolute
    time finish or once at least size bytes have been sent. As in Days'
    scalar/source.rs, even the last packet has packet_size bytes. Omit both
    limits for an unbounded flow.

    Construct sources in flow order to reserve their first IDs. Each source
    feeds its host's transmit queue by default. A tap can go in between.
    """

    def __init__(
        self,
        host: Host,
        packet_size: int,
        interval: float,
        *,
        size: int | None = None,
        initial_delay: float = 0,
        finish: float | None = None,
        flow_id: Hashable = 0,
        dst: Hashable = "destination",
    ) -> None:
        self.interval_ns = to_ns(interval)
        if self.interval_ns <= 0:
            raise ValueError("interval must round to at least one nanosecond.")
        if packet_size <= 0:
            raise ValueError("packet_size must be positive.")
        if initial_delay < 0 or (size is not None and size < 0):
            raise ValueError("initial_delay and size must be nonnegative.")
        self.host = host
        self.env = host.env
        self.packet_size = packet_size
        self.size = size
        self.finish_ns = None if finish is None else to_ns(finish)
        self.flow_id = flow_id
        self.dst = dst
        self.packets_sent = 0
        self.sent_size = 0
        self.out: Any = host.tx
        self._next = self._schedule(to_ns(self.env.now) + to_ns(initial_delay))
        self.action = self.env.process(self.run())

    def _schedule(self, when: int) -> tuple[ScheduledEvent, int] | None:
        if self.size is not None and self.sent_size >= self.size:
            return None
        if self.finish_ns is not None and when >= self.finish_ns:
            return None
        tick = ScheduledEvent(self.env, when, ARRIVAL, self.host.origin.draw())
        return tick, self.host.next_packet_id()

    def run(self) -> Generator[ScheduledEvent, None, None]:
        """Advance from one absolute emission time to the next, even if busy."""
        while self._next is not None:
            tick, packet_id = self._next
            yield tick
            packet = Packet(
                self.env.now,
                self.packet_size,
                packet_id,
                src=self.host.origin.number,
                dst=self.dst,
                flow_id=self.flow_id,
            )
            packet.uid = packet_id
            self.packets_sent += 1
            self.sent_size += self.packet_size
            # Reserve the next packet before the card can request service.
            self._next = self._schedule(tick.time_ns + self.interval_ns)
            self.out.put(packet)
