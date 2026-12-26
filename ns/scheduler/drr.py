"""Deficit round robin, after Shreedhar and Varghese (1996).

Days' scalar/round_robin.rs scans fixed class numbers instead of the paper's
active list. A wrap grants byte credit to every head that needs more.
"""

from collections.abc import Hashable
from fractions import Fraction
from math import isfinite

import simpy

from ns.packet.packet import Packet
from ns.scheduler.base import (
    FIFO, Classifier, QueuedPacket, Scheduler, by_flow, class_order, class_values,
)
from ns.utils.schedule import Origin


class DRRServer(Scheduler):
    """Share link bytes in proportion to class weights.

    The smallest quantum is 1500 bytes or the configured MTU if larger.
    Jumbo packets accumulate multiple grants without delaying the link.
    """

    MIN_QUANTUM = 1500

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
        weights: list | dict,
        flow_classes: Classifier = by_flow,
        mtu_bytes: int = 1500,
        zero_buffer: bool = False,
        zero_downstream_buffer: bool = False,
        debug: bool = False,
        origin: Origin | None = None,
        waiting_limit: int | None = None,
    ) -> None:
        super().__init__(
            env, rate, flow_classes, zero_buffer, zero_downstream_buffer, debug,
            origin, waiting_limit,
        )
        if not isfinite(mtu_bytes) or mtu_bytes <= 0:
            raise ValueError("mtu_bytes must be finite and positive.")
        self.weights = weights
        classes = class_values(weights, "weights")
        self._order = class_order(classes)
        self._cursor = 0
        self.downstream_stores = {key: FIFO[Packet]() for key in self._order}
        self.deficit: dict[Hashable, float] = dict.fromkeys(classes, 0)
        self.base_quantum = max(self.MIN_QUANTUM, mtu_bytes)
        minimum = Fraction(min(classes.values()))
        # Days multiplies first and rounds the grant down to whole bytes.
        self.quantum = {
            key: self.base_quantum * Fraction(weight) // minimum
            for key, weight in classes.items()
        }

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        if class_id not in self.downstream_stores:
            raise ValueError(f"No weight configured for class {class_id!r}.")
        self.downstream_stores[class_id].append(packet)

    def _dequeue(self) -> QueuedPacket:
        while True:
            key = self._order[self._cursor]
            queue = self.downstream_stores[key]
            if queue and queue[0].size <= self.deficit[key]:
                packet = queue.popleft()
                self.deficit[key] = self.deficit[key] - packet.size if queue else 0
                return key, packet

            self._cursor += 1
            if self._cursor == len(self._order):
                self._cursor = 0
                for key, queue in self.downstream_stores.items():
                    if queue and queue[0].size > self.deficit[key]:
                        self.deficit[key] += self.quantum[key]
