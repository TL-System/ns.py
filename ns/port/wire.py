"""Overlapping propagation delays on a FIFO link.

A wire is the link itself. It takes no time to put a packet onto it (a port does
that), but each packet needs a while to travel to the other end, and may be lost
on the way. Many packets can be on their way at the same time, and they arrive
in the order in which they entered.

With a fixed delay a sender can book the arrival as soon as it knows when
the last bit will leave. `carry` schedules that arrival without an event at
the near end. The wire remembers both times so its counters and store show
a packet only once it has actually entered the link.
"""

import random
from collections import deque
from collections.abc import Callable
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.port.port import Transmissions
from ns.scheduler.credit import refuse_loss
from ns.utils.schedule import Origin, call_at, processed, seconds, to_ns


class Wire:
    """Propagate each surviving packet without letting it overtake another.

    At entry, test loss using loss_dist(packet_id=...) if supplied, then use
    the fixed delay or draw delay_dist() for survivors. Earlier versions drew
    these when the wire's process reached each packet. A seeded run with random
    loss or delay can differ from v0.5.0 when components share Python's random
    generator.

    Pass origin=port.origin to order events with the upstream port. The wire
    rounds entry time and delay to the nearest nanosecond and reads `out` at
    delivery.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    delay_dist: float or function
        propagation delay in seconds, or a no-argument function returning one.
        A negative value counts as zero.
    loss_dist: function or None
        a function of packet_id returning the probability, from 0 to 1, that
        the packet is lost. Defaults to None, which loses nothing.
    wire_id: int or str
        a name used in debug messages. Defaults to 0.
    debug: bool
        whether to print entries, losses and exits. Defaults to False.
    origin: Origin or None
        orders events at the same nanosecond. Defaults to None, which creates
        a new one.
    """

    def __init__(
        self,
        env: simpy.Environment,
        delay_dist: float | Callable[[], float],
        loss_dist: Callable[..., float] | None = None,
        wire_id: int | str = 0,
        debug: bool = False,
        origin: Origin | None = None,
    ) -> None:
        self.env = env

        # What the link does to each packet.
        self.delay_dist = delay_dist
        self.loss_dist = loss_dist

        # A name for debug messages, and whether to print them.
        self.wire_id = wire_id
        self.debug = debug

        # The receiving end, to be connected by the caller.
        self.out: Any = None

        # Orders this wire's events among others at the same nanosecond.
        self.origin = origin or Origin()

        # Each booking holds the entry and arrival times in ns and the packet.
        # Keep the times here since a packet can travel along two paths.
        self._booked: deque[tuple[int, int, Packet]] = deque()
        self._received = 0  # Includes future entries and losses.
        self._delivery = self._deliver

        # One already finished event, returned for every packet that survives.
        self._accepted = processed(env)

    @property
    def fixed_ns(self) -> int:
        """Positive delay in ns if the sender can book ahead, zero otherwise."""
        delay = self.delay_dist
        if not isinstance(delay, (int, float)) or self.loss_dist is not None or self.debug:
            return 0
        return max(0, to_ns(delay))

    @property
    def store(self) -> Transmissions:
        """Packets that entered the link and have yet to reach the far end.

        This is a copy for the current moment, so read it again after each step.
        """
        now = to_ns(self.env.now)
        return Transmissions((end, packet) for start, end, packet in self._booked if start <= now)

    @property
    def packets_rec(self) -> int:
        """Count entries up to this instant, including packets lost at entry."""
        now = to_ns(self.env.now)
        return self._received - sum(start > now for start, _, _ in self._booked)

    @packets_rec.setter
    def packets_rec(self, count: int) -> None:
        # A script can start counting again, for example after a warm-up.
        self._received += count - self.packets_rec

    def put(self, packet: Packet) -> simpy.Event | None:
        """Schedule one FIFO delivery, or return None for a lost packet."""
        # Count the packet before the loss test, which may read the counter.
        self._received += 1
        packet.current_time = self.env.now
        if self.debug:
            print(f"Entered wire #{self.wire_id} at {self.env.now}: {packet}")

        # Decide on loss right away: a uniform draw between 0 and 1 falls below
        # the loss probability that often.
        if self.loss_dist is not None and random.uniform(0, 1) < self.loss_dist(
            packet_id=packet.packet_id
        ):
            # A link with credits must not lose packets: this raises for one.
            refuse_loss(packet)

            if self.debug:
                print(f"Dropped on wire #{self.wire_id} at {self.env.now:.3f}: {packet}")
            return None

        self._book(packet, to_ns(self.env.now))
        return self._accepted

    def carry(self, packet: Packet, start_ns: int) -> None:
        """Take a packet that will enter at `start_ns` nanoseconds, now or later.

        Only for a wire whose delay is fixed: nothing is drawn or tested.
        """
        self._received += 1
        packet.current_time = seconds(start_ns)
        self._book(packet, start_ns)

    def _book(self, packet: Packet, start_ns: int) -> None:
        """Schedule the arrival of a packet that enters at `start_ns`."""
        # Delays overlap. Each packet starts its own trip at the near end.
        delay = self.delay_dist
        if not isinstance(delay, (int, float)):
            delay = delay()
        delivery = start_ns + max(0, to_ns(delay))

        # A wire cannot reorder. If a shorter delay would let this packet pass
        # the one ahead, hold it back to arrive in that same nanosecond.
        if self._booked:
            delivery = max(delivery, self._booked[-1][1])

        # Schedule the arrival. Keys rise with each draw, so packets arriving in
        # the same nanosecond are delivered in the order they entered.
        self._booked.append((start_ns, delivery, packet))
        call_at(self.env, delivery, self._delivery, packet, key=self.origin.draw())

    def _deliver(self, packet: Packet) -> None:
        """Take a packet off the wire and hand it to `out`."""
        # Deliveries keep entry order, so this packet is the oldest one.
        self._booked.popleft()

        if self.debug:
            print(f"Left wire #{self.wire_id} at {self.env.now:.3f}: {packet}")

        self.out.put(packet)
