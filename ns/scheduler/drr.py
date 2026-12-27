"""Deficit round robin, after Shreedhar and Varghese (1996).

Round robin takes turns between classes. Taking turns packet by packet would
favor classes with large packets, so deficit round robin (DRR) shares bytes
instead. Each class has a balance, its deficit, in bytes. The balance is topped
up by a fixed amount, the quantum, and a class may send its oldest packet only
if the balance covers it. What is left over carries to the next round, as long
as the class still has packets waiting.

A tiny example. Classes 0 and 1 have equal weights, so each gets a quantum of
1500 bytes. Each has three packets of 1000 bytes. After the first top-up, each
sends one packet and keeps 500 bytes. After the second, each has 2000 bytes and
sends two. The order is 0, 1, 0, 0, 1, 1.

ns.py follows Days, the author's simulator written in Rust, whose rules differ
from the paper in these ways. The paper rotates a list of active flows. Days'
scalar/round_robin.rs scans fixed class numbers. A wrap, when the scan passes
the last class and starts over, grants byte credit to every head that needs
more. So a class is not topped up each time it is visited, and a class whose
balance already covers its oldest packet gets nothing. The quantum of a class
is rounded down to whole bytes, and the class with the smallest weight gets
1500 bytes. ns.py raises that figure to `mtu_bytes` if it is larger.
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
    Jumbo packets (larger than a quantum) accumulate multiple grants without
    delaying the link: the grants are bookkeeping and take no simulated time.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    rate: float
        link rate in bits/s.
    weights: list or dict
        relative byte share of each class, by class number or class name.
    flow_classes: function
        maps a packet to its class. Defaults to the flow ID.
    mtu_bytes: int
        largest ordinary packet in bytes (maximum transmission unit). Defaults
        to 1500.

    The remaining parameters are those of `ns.scheduler.base.Scheduler`.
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

        # The fixed scan order, and each class's position (rank) in it.
        self._order = class_order(classes)
        self._rank = {key: i for i, key in enumerate(self._order)}

        # The ranks of the classes that have packets waiting, in scan order, and
        # the rank at which the scan stands.
        self._active: list[int] = []
        self._cursor = 0

        # One FIFO queue and one balance in bytes per class.
        self.downstream_stores: dict[Hashable, FIFO[Packet]] = defaultdict(FIFO)
        self.deficit: dict[Hashable, float] = dict.fromkeys(classes, 0)

        # Quanta in bytes, in proportion to the weights. The smallest weight
        # gets `base_quantum`.
        self.base_quantum = max(self.MIN_QUANTUM, mtu_bytes)

        # Through str, a weight of 0.1 means exactly 1/10.
        shares = {key: Fraction(str(weight)) for key, weight in classes.items()}
        minimum = min(shares.values())

        # Days multiplies first and rounds the grant down to whole bytes.
        self.quantum = {key: self.base_quantum * share // minimum for key, share in shares.items()}

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        """Append to the class queue, activating the class if it was empty."""
        if class_id not in self._rank:
            raise ValueError(f"No weight configured for class {class_id!r}.")
        queue = self.downstream_stores[class_id]
        if not queue:
            # Keep the fixed class order even when flows activate in reverse.
            insort(self._active, self._rank[class_id])
        queue.append(packet)

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        """Scan from the cursor for a class whose balance covers its packet."""

        # A short cut for a queue with a single packet.
        if self._waiting.packet_count == 1 and not self._paused and not peek:
            # The only head must win, and draining it erases any new credit.
            self._cursor = self._active.pop()
            key = self._order[self._cursor]
            self.deficit[key] = 0
            return key, self.downstream_stores[key].popleft()

        # `positions` says where the first eligible packet of each class is. It
        # is only needed while something is paused.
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

        # A preview works on a copy of the balances, so that it spends nothing.
        deficit = self.deficit.copy() if peek else self.deficit

        # Start at the cursor. A class may send again while its balance lasts,
        # so the cursor stays on the class that sent last.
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

            # Look at the oldest eligible packet of this class.
            rank = active[pos]
            key = self._order[rank]
            queue = self.downstream_stores[key]
            index = 0 if positions is None else positions[rank]
            packet = queue[index]
            if packet.size <= deficit[key]:
                if not peek:
                    # Take the packet and charge its bytes to the class.
                    self._cursor = rank
                    del queue[index]
                    deficit[key] -= packet.size

                    # An emptied class keeps no credit for later.
                    if not queue:
                        deficit[key] = 0
                        if positions is None:
                            self._active.pop(pos)
                        else:
                            self._active.remove(rank)
                return key, packet
            pos += 1
