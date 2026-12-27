"""FIFO service with a scheduling decision at the start of each packet."""

from collections import deque
from collections.abc import Hashable

import simpy

from ns.packet.packet import Packet
from ns.scheduler.base import Classifier, QueuedPacket, Scheduler, by_flow
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
from ns.utils.schedule import Origin


class FIFOServer(Scheduler):
    """Serve packets in arrival order. For plain links use ns.port.port.Port."""

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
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
        self._queue: deque[QueuedPacket] = deque()

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        self._queue.append((class_id, packet))

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        return self._from_fifo(self._queue, peek)
