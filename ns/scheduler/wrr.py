"""Weighted round robin, after Katevenis, Sidiropoulos and Courcoubetis (1991).

The classes take turns, and on its turn a class sends as many packets as its
weight says. The turn passes on when the class has nothing left to send or has
used up its allowance.

A tiny example. Classes 0 and 1 have weights 2 and 1, and each has plenty of
packets. The order is 0, 0, 1, 0, 0, 1: class 0 sends two packets for each one
of class 1. If class 1 had packets ten times as large, it would still send one
per turn and so get far more than its share of the bytes.

The original schedules fixed-size cells in ATM switches. Days, the author's
simulator written in Rust, applies the same packet allowance to variable-size
traffic, so byte shares can differ.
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
    A packet that arrives before that selection can thus still join the visit,
    and an idle link keeps its place in the turns.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    rate: float
        link rate in bits/s.
    weights: list or dict
        packets per visit for each class, as whole numbers.
    flow_classes: function
        maps a packet to its class. Defaults to the flow ID.

    The remaining parameters are those of `ns.scheduler.base.Scheduler`.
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

        # The order of the turns, whose turn it is, and how many packets that
        # class has sent in this visit.
        self._order = class_order(self.weights)
        self._cursor = 0
        self._sent = 0

        # One FIFO queue per class.
        self.downstream_stores = {key: FIFO[Packet]() for key in self._order}

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        self.downstream_stores[class_id].append(packet)

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        """Continue the current visit, or move on to the next class with work."""

        # Work on copies, so that a preview changes nothing.
        cursor, sent = self._cursor, self._sent

        # An exhausted visit can wrap back to the same class. An entirely
        # paused queue must stop instead of scanning indefinitely.
        for _ in range(len(self._order) + 1):
            key = self._order[cursor]
            queue = self.downstream_stores[key]

            # This class goes if it has work and allowance left.
            if queue and sent < self.weights[key]:
                index = self._head(key, queue) if self._paused else 0
                if index is not None:
                    packet = queue[index]
                    if not peek:
                        self._cursor, self._sent = cursor, sent + 1
                        del queue[index]
                    return key, packet

            # Its visit is over. The next class starts with a full allowance.
            sent = 0
            cursor = (cursor + 1) % len(self._order)
        return None
