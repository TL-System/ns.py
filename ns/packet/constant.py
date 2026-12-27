"""A constant packet distribution on a host's nanosecond clock.

The simplest traffic source: packets of one size, one every `interval`, on the
schedule that Days (a simulator written in Rust) uses. It keeps time in whole
nanoseconds, so that rounding errors do not pile up over many packets.
"""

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

    Parameters
    ----------
    host: Host
        the machine that sends the packets.
    packet_size: int
        size of every packet in bytes.
    interval: float
        time from one packet to the next in seconds, rounded to nanoseconds.
    size: int or None
        how many bytes to send in all. Defaults to None, which is unlimited.
    initial_delay: float
        seconds from now until the first packet. Defaults to 0.
    finish: float or None
        simulation time in seconds at which sending stops. Defaults to None,
        which is never.
    flow_id: hashable
        the flow ID of the packets. Defaults to 0.
    dst: hashable
        the destination of the packets. Defaults to "destination".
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
        # Refuse settings that would never finish or make no sense.
        self.interval_ns = to_ns(interval)
        if self.interval_ns <= 0:
            raise ValueError("interval must round to at least one nanosecond.")
        if packet_size <= 0:
            raise ValueError("packet_size must be positive.")
        if initial_delay < 0 or (size is not None and size < 0):
            raise ValueError("initial_delay and size must be nonnegative.")

        self.host = host
        self.env = host.env

        # What to send: bytes per packet, bytes in all, and the stop time.
        self.packet_size = packet_size
        self.size = size
        self.finish_ns = None if finish is None else to_ns(finish)

        # Written into every packet.
        self.flow_id = flow_id
        self.dst = dst

        # What has been sent so far, in packets and in bytes.
        self.packets_sent = 0
        self.sent_size = 0

        self.out: Any = host.tx

        # The next packet's wakeup event and reserved ID, or None when done.
        self._next = self._schedule(to_ns(self.env.now) + to_ns(initial_delay))

        # As in Days, a flow that starts too late to send still takes the ID of
        # its first packet. The host's other flows then keep the IDs that they
        # would have in a longer run. Only an empty flow takes none.
        if self._next is None and size != 0:
            host.next_packet_id()

        self.action = self.env.process(self.run())

    def _schedule(self, when: int) -> tuple[ScheduledEvent, int] | None:
        """Plan the packet due at `when` nanoseconds, unless a limit is reached."""
        if self.size is not None and self.sent_size >= self.size:
            return None
        if self.finish_ns is not None and when >= self.finish_ns:
            return None

        # The event's key fixes its place among events of the same instant, and
        # the ID numbers the packet. Both are drawn now, ahead of time.
        tick = ScheduledEvent(self.env, when, ARRIVAL, self.host.origin.draw())
        return tick, self.host.next_packet_id()

    def run(self) -> Generator[ScheduledEvent]:
        """Advance from one absolute emission time to the next, even if busy.

        The host's link being busy does not delay the source. Packets then wait
        in the host's transmit queue.
        """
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
            # ("The card" is the host's network card, which draws its own event
            # keys from the same counter when `put` wakes it.)
            self._next = self._schedule(tick.time_ns + self.interval_ns)

            self.out.put(packet)
