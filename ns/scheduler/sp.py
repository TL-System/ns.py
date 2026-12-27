"""Static priority with FIFO ties, as in Days' scalar/sp.rs."""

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
        self.element_id = uuid.uuid1()
        self.prio = class_values(priorities, "priorities", positive=False)
        levels = sorted(set(self.prio.values()), reverse=True)
        self.downstream_stores = {level: FIFO[QueuedPacket]() for level in levels}

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        priority = self.prio[class_id]
        packet.prio[self.element_id] = priority
        self.downstream_stores[priority].append((class_id, packet))

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        for queue in self.downstream_stores.values():
            if queue:
                winner = self._from_fifo(queue, peek)
                if winner is not None:
                    return winner
        return None
