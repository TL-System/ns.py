"""Weighted fair queueing after Parekh and Gallager (1993), as in Days.

The fluid reference shares bits among backlogged classes. Packet service
is nonpreemptive, breaking equal virtual finish tags in admission order.
"""

from collections.abc import Hashable
from fractions import Fraction
from heapq import heappush

import simpy

from ns.packet.packet import Packet
from ns.scheduler.base import Classifier, QueuedPacket, Scheduler, by_flow, class_values
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
from ns.utils.schedule import NS_PER_SECOND, Origin


class WFQServer(Scheduler):
    """Serve the smallest exact finish tag across all waiting packets.

    A class contributes its weight until its last *fluid* finish, even when
    its last physical packet has already left. Flows mapped to one class
    share the same finish history.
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
        # Through str, 0.1 means 1/10 and a numpy integer cannot overflow.
        self.weights = {
            key: Fraction(str(weight)) for key, weight in class_values(weights, "weights").items()
        }
        self._queue: list[tuple[Fraction, int, QueuedPacket]] = []
        self._finish: dict[Hashable, Fraction] = {}
        self._vtime = Fraction(0)
        self._last_update = 0

    def _advance(self, now: int) -> None:
        """Spend elapsed link bits, changing the shares at each fluid finish."""
        rate = Fraction(float(self.rate))
        work = rate * Fraction(now - self._last_update, NS_PER_SECOND)
        while work:
            active = [key for key, end in self._finish.items() if end > self._vtime]
            if not active:
                break
            weight = sum(self.weights[key] for key in active)
            end = min(self._finish[key] for key in active)
            cost = (end - self._vtime) * weight
            if work <= cost:
                self._vtime += work / weight
                break
            self._vtime = end
            work -= cost

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        weight = self.weights[class_id]
        # Only an arrival needs the clock. Between arrivals the fluid shares
        # depend solely on finish tags, regardless of physical completions.
        if not self._queue and self.current_packet is None:
            self._vtime = Fraction(0)
            self._finish.clear()
        elif now != self._last_update:
            self._advance(now)
        self._last_update = now

        start = max(self._vtime, self._finish.get(class_id, self._vtime))
        # Convert packet bytes to bits before sharing by class weight.
        tag = start + 8 * Fraction(float(packet.size)) / weight
        self._finish[class_id] = tag
        heappush(self._queue, (tag, self.packets_received, (class_id, packet)))

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        return self._from_heap(self._queue, peek)
