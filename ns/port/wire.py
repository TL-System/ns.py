"""Overlapping propagation delays on a FIFO link.

A wire is the link itself. It takes no time to put a packet onto it (a port does
that), but each packet needs a while to travel to the other end, and may be lost
on the way. Many packets can be on their way at the same time, and they arrive
in the order in which they entered.

With a fixed delay a sender can book the arrival as soon as it knows when
the last bit will leave. `carry` schedules that arrival without an event at
the near end. The packet already carries its future entry time, but the
wire's counters and store show it only once it has entered the link.
"""

import random
from collections import deque
from collections.abc import Callable
from typing import Any, cast

import simpy

from ns.packet.packet import Packet
from ns.scheduler.credit import refuse_loss
from ns.utils.schedule import Origin, call_at, processed, seconds, to_ns

_ONE_SENDER = (
    "A wire that books ahead has one sender. To share the wire, "
    "set wire.delay_dist = lambda: delay before the run."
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


class Wire:
    """Propagate each surviving packet without letting it overtake another.

    At entry, test loss using loss_dist(packet_id=...) if supplied, then use
    the fixed delay or draw delay_dist() for survivors. Earlier versions drew
    these when the wire's process reached each packet. A seeded run with random
    loss or delay can differ from v0.5.0 when components share Python's random
    generator.

    Pass origin=port.origin for a dedicated link. For several senders give
    the wire its own origin or a delay function, so all entries have events.
    Entry and delay round to the nearest nanosecond. Delivery reads `out`.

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

        # A name for debug messages.
        self.wire_id = wire_id

        # The receiving end, to be connected by the caller.
        self.out: Any = None

        # Orders this wire's events among others at the same nanosecond.
        self.origin = origin or Origin()

        # Each booking holds the entry and arrival times in ns and the packet.
        # Keep the times here since a packet can travel along two paths.
        self._booked: deque[tuple[int, int, Packet]] = deque()
        self._carried_ns: int | None = None  # Last entry booked by the sender.
        self._received = 0  # Includes future entries and losses.
        self._delivery = self._deliver

        # What happens at wire entry.
        self.delay_dist = delay_dist
        self._loss_dist = loss_dist
        self._debug = debug

        # One already finished event, returned for every packet that survives.
        self._accepted = processed(env)

    def _check_pending(self) -> None:
        """A booking has already used the entry rules for a future packet."""
        if self._carried_ns is not None and self._carried_ns > to_ns(self.env.now):
            raise ValueError(
                "A booked packet has yet to enter the wire. Set wire options before the run. "
                "For changing loss, install a loss function and let its answer change."
            )

    @property
    def delay_dist(self) -> float | Callable[[], float]:
        return self._delay_dist

    @delay_dist.setter
    def delay_dist(self, delay: float | Callable[[], float]) -> None:
        self._check_pending()

        # Convert a constant once. A distribution is drawn only at entry.
        if callable(delay):
            self._draw = cast(Callable[[], float], delay)
            self._delay_ns = 0
        else:
            self._delay_ns = max(0, to_ns(delay))
            self._draw = None
        self._delay_dist = delay

    @property
    def loss_dist(self) -> Callable[..., float] | None:
        return self._loss_dist

    @loss_dist.setter
    def loss_dist(self, loss: Callable[..., float] | None) -> None:
        self._check_pending()
        self._loss_dist = loss

    @property
    def debug(self) -> bool:
        return self._debug

    @debug.setter
    def debug(self, enabled: bool) -> None:
        self._check_pending()
        self._debug = enabled

    @property
    def fixed_ns(self) -> int:
        """Positive delay in ns if the sender can book ahead, zero otherwise."""
        return self._delay_ns if self._loss_dist is None and not self._debug else 0

    @property
    def store(self) -> Transmissions:
        """A snapshot of the packets in flight. Read again for a new snapshot."""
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
        # An entry before or tied with a booking needs both senders' events
        # to determine the FIFO order. The booked sender has no such event.
        now = to_ns(self.env.now)
        if self._carried_ns is not None and now <= self._carried_ns:
            raise ValueError(_ONE_SENDER)

        # Count the packet before the loss test, which may read the counter.
        self._received += 1
        packet.current_time = self.env.now
        if self._debug:
            print(f"Entered wire #{self.wire_id} at {self.env.now}: {packet}")

        # Decide on loss right away: a uniform draw between 0 and 1 falls below
        # the loss probability that often.
        if self._loss_dist is not None and random.uniform(0, 1) < self._loss_dist(
            packet_id=packet.packet_id
        ):
            # A link with credits must not lose packets: this raises for one.
            refuse_loss(packet)

            if self._debug:
                print(f"Dropped on wire #{self.wire_id} at {self.env.now:.3f}: {packet}")
            return None

        self._book(packet, now)
        return self._accepted

    def carry(self, packet: Packet, start_ns: int) -> None:
        """Book ahead on a fixed wire. Nothing needs to be drawn or tested."""
        # One sender books its packets in the order in which it sends them. Two
        # can only tie if the second is empty, so that sending it takes no time.
        if self._carried_ns is not None and (
            start_ns < self._carried_ns or (start_ns == self._carried_ns and packet.size)
        ):
            raise ValueError(_ONE_SENDER)

        self._received += 1
        packet.current_time = seconds(start_ns)
        self._carried_ns = start_ns
        self._book(packet, start_ns)

    def _book(self, packet: Packet, start_ns: int) -> None:
        """Schedule the arrival of a packet that enters at `start_ns`."""
        # Delays overlap. Each packet starts its own trip at the near end.
        delay = self._delay_ns
        if self._draw is not None:
            delay = max(0, to_ns(self._draw()))
        delivery = start_ns + delay

        # A shorter delay cannot let a packet overtake the one ahead.
        if self._booked and delivery < self._booked[-1][1]:
            delivery = self._booked[-1][1]

        # The origin orders tied arrivals in the order they were booked.
        self._booked.append((start_ns, delivery, packet))
        call_at(self.env, delivery, self._delivery, packet, key=self.origin.draw())

    def _deliver(self, packet: Packet) -> None:
        """Take a packet off the wire and hand it to `out`."""
        self._booked.popleft()

        if self._debug:
            print(f"Left wire #{self.wire_id} at {self.env.now:.3f}: {packet}")

        self.out.put(packet)
