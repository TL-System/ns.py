"""Overlapping propagation delays on a FIFO link.

A wire is the link itself. It takes no time to put a packet onto it (a port does
that), but each packet needs a while to travel to the other end, and may be lost
on the way. Many packets can be on their way at the same time, and they arrive
in the order in which they entered.
"""

import random
from collections.abc import Callable
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.port.port import Transmissions
from ns.scheduler.credit import refuse_loss
from ns.utils.schedule import Origin, call_at, processed, to_ns


class Wire:
    """Propagate each surviving packet without letting it overtake another.

    At entry, test loss using loss_dist(packet_id=...) if supplied, then draw
    delay_dist() in seconds for survivors. Earlier versions drew these when the
    wire's process reached each packet. A seeded run with random loss or delay
    can differ from v0.5.0 when components share Python's random generator.

    Pass origin=port.origin to order events with the upstream port. The wire
    rounds entry time and delay to the nearest nanosecond and reads `out` at
    delivery.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    delay_dist: function
        a no-parameter function returning a propagation delay in seconds. A
        negative value counts as zero.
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
        delay_dist: Callable[[], float],
        loss_dist: Callable[..., float] | None = None,
        wire_id: int | str = 0,
        debug: bool = False,
        origin: Origin | None = None,
    ) -> None:
        self.env = env

        # What the link does to each packet.
        self.delay_dist = delay_dist
        self.loss_dist = loss_dist

        # A name for debug messages.
        self.wire_id = wire_id

        # The receiving end, to be connected by the caller.
        self.out: Any = None

        # Packets that entered the wire, including those that are then lost.
        self.packets_rec = 0
        self.debug = debug

        # Orders this wire's events among others at the same nanosecond.
        self.origin = origin or Origin()

        # The packets now on the wire, each with its arrival in nanoseconds.
        self.store = Transmissions()

        # One already finished event, returned for every packet that survives.
        self._accepted = processed(env)

    def put(self, packet: Packet) -> simpy.Event | None:
        """Schedule one FIFO delivery, or return None for a lost packet."""
        # Note the arrival and when the packet entered the link, in seconds.
        self.packets_rec += 1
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
                print(
                    f"Dropped on wire #{self.wire_id} at {self.env.now:.3f}: {packet}"
                )
            return None

        # The packet survives, so draw its delay. Each packet has its own, and
        # they run side by side: a packet does not wait for the one ahead.
        start = to_ns(self.env.now)
        delivery = start + max(0, to_ns(self.delay_dist()))

        # A wire cannot reorder. If a shorter delay would let this packet pass
        # the one ahead, hold it back to arrive in that same nanosecond.
        if self.store:
            delivery = max(delivery, self.store[-1][0])

        # Schedule the arrival. Keys rise with each draw, so packets arriving in
        # the same nanosecond are delivered in the order they entered.
        self.store.append((delivery, packet))
        call_at(self.env, delivery, self._deliver, packet, key=self.origin.draw())

        return self._accepted

    def _deliver(self, packet: Packet) -> None:
        """Take a packet off the wire and hand it to `out`."""
        # Deliveries keep entry order, so this packet is the oldest one.
        self.store.popleft()

        if self.debug:
            print(f"Left wire #{self.wire_id} at {self.env.now:.3f}: {packet}")

        self.out.put(packet)
