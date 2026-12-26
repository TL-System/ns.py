"""Overlapping propagation delays on a FIFO link."""

import random
from collections import deque
from collections.abc import Callable
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.scheduler.credit import refuse_loss
from ns.utils.schedule import Origin, call_at, processed, seconds, to_ns


class Transmissions(deque[tuple[int, Packet, simpy.Event | None]]):
    """End time, packet and optional delivery event at a port or wire."""

    @property
    def items(self) -> list[Packet]:
        return [packet for _, packet, _ in self]


class Wire:
    """Propagate each surviving packet without letting it overtake another.

    Give delay_dist in seconds or a function to draw it after testing
    loss_dist(packet_id=...) at entry. A fixed delay needs no FIFO. The wire
    rounds to nanoseconds and reads out at delivery. Pass origin=port.origin
    to order events with the upstream port.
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
        if isinstance(delay_dist, (int, float)):
            self.delay_ns, self.delay_dist = max(0, to_ns(delay_dist)), None
        else:
            self.delay_ns, self.delay_dist = 0, delay_dist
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
            refuse_loss(packet)
            if self.debug:
                print(f"Dropped on wire #{self.wire_id} at {self.env.now:.3f}: {packet}")
            return None

        start = to_ns(self.env.now)
        delivery = start + self.delay_ns
        if self.delay_dist is not None:
            delivery = start + max(0, to_ns(self.delay_dist()))
            if self.store:
                delivery = max(delivery, self.store[-1][0])
            self.store.append((delivery, packet, None))
        call_at(self.env, delivery, self._deliver, (packet, None), key=self.origin.draw())
        return self._accepted

    def propagate(self, packet: Packet, end: int, source: Origin) -> None:
        """Reserve a lossless, fixed-delay arrival before serialization ends."""
        self.packets_rec += 1
        if self.debug:
            print(f"Entered wire #{self.wire_id} at {seconds(end)}: {packet}")
        # Split the wire's 64 sequence bits between port order and FIFO order.
        key = self.origin.draw() + (source.number << 32)
        call_at(self.env, end + self.delay_ns, self._deliver, (packet, end), key=key)

    def _deliver(self, entry: tuple[Packet, int | None]) -> None:
        packet, end = entry
        if self.store:
            self.store.popleft()
        elif end is not None:
            packet.current_time = seconds(end)
        if self.debug:
            print(f"Left wire #{self.wire_id} at {self.env.now:.3f}: {packet}")
        self.out.put(packet)
