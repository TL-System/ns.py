"""Overlapping propagation delays on a FIFO link."""

import random
from collections.abc import Callable
from math import inf, nextafter
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.port.port import Transmissions
from ns.utils.schedule import Origin, call_at, processed, seconds, to_ns


class Wire:
    """Propagate each surviving packet without letting it overtake another.

    At entry, test loss using loss_dist(packet_id=...) if supplied, then draw
    delay_dist() in seconds for survivors. Earlier versions drew these when
    the wire's process reached each packet. A seeded run with loss can differ
    from v0.5.0 when several components share Python's random generator.

    Pass origin=port.origin to order events with the upstream port. The wire
    reads out at delivery. An entry between nanoseconds starts propagation at
    the next whole nanosecond. One floating-point step past a grid point counts
    as that grid point to absorb roundoff from a SimPy timeout.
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
        self.delay_dist = delay_dist
        self.loss_dist = loss_dist
        self.wire_id = wire_id
        self.out: Any = None
        self.packets_rec = 0
        self.debug = debug
        self.origin = origin or Origin()
        self.store = Transmissions()
        self._accepted = processed(env)

    def put(self, packet: Packet) -> simpy.Event | None:
        """Schedule one FIFO delivery, or return None for a lost packet."""
        self.packets_rec += 1
        packet.current_time = self.env.now
        if self.debug:
            print(f"Entered wire #{self.wire_id} at {self.env.now}: {packet}")

        if self.loss_dist is not None and random.uniform(0, 1) < self.loss_dist(
            packet_id=packet.packet_id
        ):
            if self.debug:
                print(
                    f"Dropped on wire #{self.wire_id} at {self.env.now:.3f}: {packet}"
                )
            return None

        # Preserve the link delay for paced senders without turning ordinary
        # floating-point addition (e.g. 0.1 + 0.2) into a full extra nanosecond.
        start = to_ns(self.env.now)
        if self.env.now > nextafter(seconds(start), inf):
            start += 1
        delivery = start + max(0, to_ns(self.delay_dist()))
        if self.store:
            delivery = max(delivery, self.store[-1][0])
        self.store.append((delivery, packet))
        call_at(self.env, delivery, self._deliver, packet, key=self.origin.draw())
        return self._accepted

    def _deliver(self, packet: Packet) -> None:
        self.store.popleft()
        if self.debug:
            print(f"Left wire #{self.wire_id} at {self.env.now:.3f}: {packet}")
        self.out.put(packet)
