"""VirtualClock, L. Zhang, ACM Transactions on Computer Systems (1991), §3.1."""

from collections.abc import Hashable
from heapq import heappush

import simpy

from ns.packet.packet import Packet
from ns.scheduler.base import Classifier, QueuedPacket, Scheduler, by_flow, class_values
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
from ns.utils.schedule import Origin, seconds


class VirtualClockServer(Scheduler):
    """Rank packets by per-class reserved service, in seconds.

    Each vtick is the inverse of a reserved rate in bits per second.
    The auxiliary clock orders packets without holding an idle link. The
    monitoring clock accumulates raw service from the first arrival. This
    implements the paper's forwarding rule, omitting monitoring feedback,
    periodic clock synchronization and the paper's overflow policy.
    """

    def __init__(
        self,
        env: simpy.Environment,
        rate: float,
        vticks: list | dict,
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
        self.vticks = class_values(vticks, "vticks")
        self.aux_vc = dict.fromkeys(self.vticks, 0.0)
        self.v_clocks = dict.fromkeys(self.vticks, 0.0)
        self._queue: list[tuple[float, int, QueuedPacket]] = []

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        # Seconds per bit times packet bytes times eight bits per byte.
        tick = self.vticks[class_id] * packet.size * 8
        arrival = seconds(now)
        if class_id not in self.flow_queue_count:
            self.v_clocks[class_id] = arrival
        self.v_clocks[class_id] += tick
        tag = max(arrival, self.aux_vc[class_id]) + tick
        self.aux_vc[class_id] = tag
        heappush(self._queue, (tag, self.packets_received, (class_id, packet)))

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        return self._from_heap(self._queue, peek)
