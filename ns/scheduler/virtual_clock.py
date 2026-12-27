"""VirtualClock, L. Zhang, ACM Transactions on Computer Systems (1991), §3.1.

Each class reserves a rate. Imagine a private line of exactly that rate for the
class: VirtualClock notes when each packet would have finished on that line, and
sends packets on the shared link in the order of these times. The time is only a
label for ordering. A packet never has to wait for it while the link is free.

A vtick is the time one bit takes at the reserved rate, so a packet of L bytes
advances the clock of its class by 8 * L * vtick seconds. A class that has been
idle starts again from the present, and cannot save up its unused share.

A tiny example. Class A reserves 1000 bits/s (vtick 0.001) and class B 2000
bits/s (vtick 0.0005). At time 0, two packets of A and then two of B arrive,
each of 125 bytes, or 1000 bits. A's labels are 1.0 and 2.0 seconds, B's are
0.5 and 1.0. The order is B, A, B, A. The two packets labelled 1.0 go in the
order of arrival.
"""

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

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    rate: float
        link rate in bits/s.
    vticks: list or dict
        seconds per bit of each class's reserved rate.
    flow_classes: function
        maps a packet to its class. Defaults to the flow ID.

    The remaining parameters are those of `ns.scheduler.base.Scheduler`.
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

        # Per class, in seconds: the label of its latest packet (`aux_vc`, which
        # decides the order) and the monitoring clock (`v_clocks`, which is only
        # recorded).
        self.aux_vc = dict.fromkeys(self.vticks, 0.0)
        self.v_clocks = dict.fromkeys(self.vticks, 0.0)

        # A heap of (label, arrival number, (class, packet)).
        self._queue: list[tuple[float, int, QueuedPacket]] = []

    def _enqueue(self, packet: Packet, class_id: Hashable, now: int) -> None:
        """Label the packet with its virtual finish time and push it on the heap."""

        # Seconds per bit times packet bytes times eight bits per byte.
        tick = self.vticks[class_id] * packet.size * 8
        arrival = seconds(now)

        # The monitoring clock starts at the first packet of the class, and then
        # only adds up the service asked for. An unknown class has raised above.
        if class_id not in self.flow_queue_count:
            self.v_clocks[class_id] = arrival
        self.v_clocks[class_id] += tick

        # The auxiliary clock first catches up with real time, then advances.
        tag = max(arrival, self.aux_vc[class_id]) + tick
        self.aux_vc[class_id] = tag
        heappush(self._queue, (tag, self.packets_received, (class_id, packet)))

    def _dequeue(self, peek: bool = False) -> QueuedPacket | None:
        return self._from_heap(self._queue, peek)
