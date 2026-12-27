"""FIFO service with a scheduling decision at the start of each packet.

"First in, first out" is the order in which `ns.port.port.Port` sends too. The
port works out each departure when a packet arrives. `FIFOServer` instead
decides packet by packet, when the link is free, as every scheduler does. It can
therefore use what the other schedulers offer: ECN marks, PFC, credits and
telemetry.
"""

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
    """Serve packets in arrival order. For plain links use ns.port.port.Port.

    The parameters are those of `ns.scheduler.base.Scheduler`.
    """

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

        # One queue of (class, packet) pairs for all classes.
        self._queue: deque[QueuedPacket] = deque()

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        self._queue.append((class_id, packet))

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        return self._from_fifo(self._queue, peek)
