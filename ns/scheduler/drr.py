"""Deficit round robin, after Shreedhar and Varghese (1996).

The paper rotates a list of active flows. Days' scalar/round_robin.rs scans
fixed class numbers. A wrap grants byte credit to every head that needs more.
"""

from bisect import bisect_left, insort
from collections import defaultdict
from collections.abc import Hashable
from fractions import Fraction
from math import isfinite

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


class DRRServer(Scheduler):
    """Share link bytes in proportion to class weights.

    Visits follow increasing class numbers, or dictionary order for names.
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
        if not isfinite(mtu_bytes) or mtu_bytes <= 0:
            raise ValueError("mtu_bytes must be finite and positive.")
        self.weights = weights
        classes = class_values(weights, "weights")
        self._order = class_order(classes)
        self._rank = {key: i for i, key in enumerate(self._order)}
        self._active: list[int] = []
        self._cursor = 0
        self.downstream_stores: dict[Hashable, FIFO[Packet]] = defaultdict(FIFO)
        self.deficit: dict[Hashable, float] = dict.fromkeys(classes, 0)
        self.base_quantum = max(self.MIN_QUANTUM, mtu_bytes)
        # Through str, a weight of 0.1 means exactly 1/10.
        shares = {key: Fraction(str(weight)) for key, weight in classes.items()}
        minimum = min(shares.values())
        # Days multiplies first and rounds the grant down to whole bytes.
        self.quantum = {key: self.base_quantum * share // minimum for key, share in shares.items()}

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        if class_id not in self._rank:
            raise ValueError(f"No weight configured for class {class_id!r}.")
        queue = self.downstream_stores[class_id]
        if not queue:
            # Keep the fixed class order even when flows activate in reverse.
            insort(self._active, self._rank[class_id])
        queue.append(packet)

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        if self.total_packets() == 1 and not self._paused and not peek:
            # The only head must win, and draining it erases any new credit.
            self._cursor = self._active.pop()
            key = self._order[self._cursor]
            self.deficit[key] = 0
            return key, self.downstream_stores[key].popleft()

        active = self._active
        positions: dict[int, int] | None = None
        if self._paused:
            # Paused priorities neither compete nor earn new grants.
            positions = {}
            for rank in active:
                key = self._order[rank]
                index = self._head(key, self.downstream_stores[key])
                if index is not None:
                    positions[rank] = index
            if not positions:
                return None
            active = list(positions)

        deficit = self.deficit.copy() if peek else self.deficit
        pos = bisect_left(active, self._cursor)
        while True:
            if pos == len(active):
                # Wrap and grant bytes to every head that needs more credit.
                for rank in active:
                    key = self._order[rank]
                    queue = self.downstream_stores[key]
                    index = 0 if positions is None else positions[rank]
                    if queue[index].size > deficit[key]:
                        deficit[key] += self.quantum[key]
                pos = 0

            rank = active[pos]
            key = self._order[rank]
            queue = self.downstream_stores[key]
            index = 0 if positions is None else positions[rank]
            packet = queue[index]
            if packet.size <= deficit[key]:
                if not peek:
                    self._cursor = rank
                    del queue[index]
                    deficit[key] -= packet.size
                    if not queue:
                        deficit[key] = 0
                        if positions is None:
                            self._active.pop(pos)
                        else:
                            self._active.remove(rank)
                return key, packet
            pos += 1
