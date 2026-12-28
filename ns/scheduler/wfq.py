"""Weighted fair queueing after Parekh and Gallager (1993), as in Days.

The ideal would be a link that serves all waiting classes at the same time,
like water through several pipes, each in proportion to its weight. This ideal
is called the fluid reference. A real link sends one whole packet at a time, so
weighted fair queueing (WFQ) works out when each packet would finish in the
fluid system, and sends the packets in that order.

To do this cheaply it keeps a second clock, the virtual time V. V advances by
the bits the link can send divided by the total weight of the classes that are
busy in the fluid system, so it runs fast when few classes compete. A packet of
L bytes gets the finish tag max(V, previous finish of its class) + 8 * L /
weight. The tag is fixed when the packet arrives, and the smallest one goes
first.

A tiny example. Class A has weight 1 and class B weight 2. Two packets of A and
then four of B, all of 1000 bytes, arrive at once at an idle link. A's tags are
8000 and 16000. B's are 4000, 8000, 12000 and 16000. The order is B, A, B, B,
A, B: B gets two packets through for each one of A. On a tie the earlier
arrival wins.

The fluid reference shares bits among backlogged classes. Packet service
is nonpreemptive, breaking equal virtual finish tags in admission order.

The rules are those of Days, the author's simulator written in Rust. V and all
tags restart at zero when a packet arrives at a scheduler with nothing waiting
and nothing being sent. V follows elapsed time at the link rate, even while a
paused priority keeps the real link from sending. All arithmetic is exact, with
`Fraction`. Floating point would not do: six additions of 1/6 give slightly
less than 1, and a tag that should tie with another, and lose to the earlier
arrival, would win. The order of packets would then differ from Days.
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

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    rate: float
        link rate in bits/s.
    weights: list or dict
        relative share of each class, by class number or class name.
    flow_classes: function
        maps a packet to its class. Defaults to the flow ID.

    The remaining parameters are those of `ns.scheduler.base.Scheduler`.
    """

    # The clock assumes that its classes get the whole link.
    accepts_trimming = False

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

        # A heap of (finish tag, arrival number, (class, packet)), and the latest
        # tag given to each class. Tags and V count bits per unit of weight.
        self._queue: list[tuple[Fraction, int, QueuedPacket]] = []
        self._finish: dict[Hashable, Fraction] = {}

        # The virtual time V, and the nanosecond up to which it is computed.
        self._vtime = Fraction(0)
        self._last_update = 0

    def _advance(self, now: int) -> None:
        """Spend elapsed link bits, changing the shares at each fluid finish."""

        # The bits the link could send since the last update.
        rate = Fraction(float(self.rate))
        work = rate * Fraction(now - self._last_update, NS_PER_SECOND)

        while work:
            # A class is busy in the fluid system while V is short of its last tag.
            active = [key for key, end in self._finish.items() if end > self._vtime]
            if not active:
                break

            # How many bits it takes to bring V to the next finish.
            weight = sum(self.weights[key] for key in active)
            end = min(self._finish[key] for key in active)
            cost = (end - self._vtime) * weight

            # Not enough bits to get there: V advances part of the way.
            if work <= cost:
                self._vtime += work / weight
                break

            # One class finishes: V jumps there, and the rest of the bits are
            # shared among fewer classes.
            self._vtime = end
            work -= cost

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        """Stamp the packet with its finish tag and push it on the heap."""

        # An unknown class raises here, before any state changes.
        weight = self.weights[class_id]

        # Only an arrival needs the clock. Between arrivals the fluid shares
        # depend solely on finish tags, regardless of physical completions.
        # The clock restarts after an idle time, which takes two things: no
        # packet is waiting, and the latest transmission ended before this
        # nanosecond. An arrival at the very end of a transmission finds no
        # idle time and still belongs to the busy one.
        if not self._queue and self._free_ns < now:
            self._vtime = Fraction(0)
            self._finish.clear()
            start = self._vtime
        else:
            # Bring V up to this instant, once per nanosecond.
            if now != self._last_update:
                self._advance(now)

            # Start where the class left off, or at V if that is later.
            start = max(self._vtime, self._finish.get(class_id, self._vtime))
        self._last_update = now

        # Convert packet bytes to bits before sharing by class weight.
        tag = start + 8 * Fraction(float(packet.size)) / weight
        self._finish[class_id] = tag

        # The arrival count breaks ties between equal tags.
        heappush(self._queue, (tag, self.packets_received, (class_id, packet)))

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        return self._from_heap(self._queue, peek)
