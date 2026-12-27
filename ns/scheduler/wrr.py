"""Weighted round robin, after Katevenis, Sidiropoulos and Courcoubetis (1991).

The original schedules fixed-size cells in ATM switches. Days applies the
same packet allowance to variable-size traffic, so byte shares can differ.
"""

from collections.abc import Hashable

import simpy

from ns.packet.packet import Packet
from ns.scheduler.base import (
    FIFO,
    Classifier,
    QueuedPacket,
    Scheduler,
    by_flow,
    class_order,
    class_values,
)
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
from ns.utils.schedule import Origin


class WRRServer(Scheduler):
    """Send up to weight packets per visit, in FIFO order within each class.

    Classes are visited in numeric order, or in dictionary order for names.
    The visit ends when the next selection finds an empty queue or no allowance.
    """

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
        weights: list | dict,
        flow_classes: Classifier = by_flow,
        zero_buffer: bool = False,
        zero_downstream_buffer: bool = False,
        debug: bool = False,
        origin: Origin | None = None,
        waiting_limit: int | None = None,
        *,
        ecn: ECNRamp | None = None,
        pfc: PFC | None = None,
        credit: Credit | None = None,
        telemetry: bool = False,
    ) -> None:
        super().__init__(
            env,
            rate,
            flow_classes,
            zero_buffer,
            zero_downstream_buffer,
            debug,
            origin,
            waiting_limit,
            ecn,
            pfc,
            credit,
            telemetry,
        )
        self.weights = class_values(weights, "weights")
        if any(not weight.is_integer() for weight in self.weights.values()):
            raise ValueError("WRR weights must be whole packet counts.")
        self._order = class_order(self.weights)
        self._cursor = 0
        self._sent = 0
        self.downstream_stores = {key: FIFO[Packet]() for key in self._order}

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        self.downstream_stores[class_id].append(packet)

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        cursor, sent = self._cursor, self._sent
        # An exhausted visit can wrap back to the same class. An entirely
        # paused queue must stop instead of scanning indefinitely.
        for _ in range(len(self._order) + 1):
            key = self._order[cursor]
            queue = self.downstream_stores[key]
            if queue and sent < self.weights[key]:
                index = self._head(key, queue) if self._paused else 0
                if index is not None:
                    packet = queue[index]
                    if not peek:
                        self._cursor, self._sent = cursor, sent + 1
                        del queue[index]
                    return key, packet
            sent = 0
            cursor = (cursor + 1) % len(self._order)
        return None
