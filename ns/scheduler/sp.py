"""Static priority with FIFO ties, as in Days' scalar/sp.rs.

Every class has a fixed priority. Whenever the link becomes free, the oldest
packet of the highest priority that has one waiting goes next. Days is the
author's simulator, written in Rust.

A tiny example. Class 0 has priority 1 and class 1 priority 2. Packets a and b
of class 0 and then c of class 1 arrive at once at an idle link: c is sent
first, then a, then b. Had c arrived while a was being sent, a would still have
finished first.

A class of low priority gets no service at all while higher ones keep the link
busy. This is called starvation.
"""

import uuid
from collections.abc import Hashable

import simpy

from ns.packet.packet import Packet
from ns.scheduler.base import (
    FIFO,
    Classifier,
    QueuedPacket,
    Scheduler,
    by_flow,
    class_values,
)
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
from ns.utils.schedule import Origin


class SPServer(Scheduler):
    """Serve larger priorities first without interrupting a transmission.

    A list indexes priorities by class number. A dictionary maps class IDs to
    priorities. Classes with the same priority share a FIFO in arrival order.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    rate: float
        link rate in bits/s.
    priorities: list or dict
        priority of each class. A larger number is more urgent.
    flow_classes: function
        maps a packet to its class. Defaults to the flow ID.

    The remaining parameters are those of `ns.scheduler.base.Scheduler`.
    """

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
        priorities: list | dict,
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

        # The name under which this server notes a priority in each packet.
        self.element_id = uuid.uuid1()

        # One FIFO per priority level, kept from the highest to the lowest.
        self.prio = class_values(priorities, "priorities", positive=False)
        levels = sorted(set(self.prio.values()), reverse=True)
        self.downstream_stores = {level: FIFO[QueuedPacket]() for level in levels}

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        """Join the FIFO of the class's priority."""
        priority = self.prio[class_id]
        packet.prio[self.element_id] = priority
        self.downstream_stores[priority].append((class_id, packet))

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        """Take from the highest priority that has an eligible packet."""
        for queue in self.downstream_stores.values():
            if queue:
                winner = self._from_fifo(queue, peek)
                if winner is not None:
                    return winner
        return None
