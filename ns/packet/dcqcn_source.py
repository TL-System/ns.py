"""Unreliable DCQCN, Zhu et al., SIGCOMM 2015, §3.

Days uses the Mellanox reaction point and a discrete pacing clock. Each
tick earns credit at the current rate and can send at most one packet.
The notification point spaces CNPs independently for each flow.
"""

from collections.abc import Generator, Hashable
from typing import Any

import simpy

from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.utils.schedule import NS_PER_SECOND, TIMER, ScheduledEvent, to_ns


class DCQCNSink(PacketSink):
    """Report marked arrivals with a 64-byte CNP through the receiving host.

    The interval is in seconds. Zero sends a CNP for every marked packet.
    All data, including a packet that earns no CNP, counts in PacketSink.
    """

    def __init__(
        self, env: simpy.Environment, *, host: Host, cnp_interval: float = 0,
        rec_arrivals: bool = True, rec_waits: bool = True,
    ) -> None:
        if cnp_interval < 0:
            raise ValueError("cnp_interval must be nonnegative.")
        super().__init__(env, rec_arrivals=rec_arrivals, rec_waits=rec_waits)
        self.host = host
        self.out: Any = host.tx
        self.cnp_interval_ns = to_ns(cnp_interval)
        self.cnps_sent = 0
        self._next_cnp_ns: dict[Hashable, int] = {}

    def put(self, packet: Packet) -> simpy.Event:
        """Echo the triggering packet's ID when its flow can send a CNP."""
        super().put(packet)
        fid = packet.flow_id
        now = to_ns(self.env.now)
        if packet.ce and now >= self._next_cnp_ns.get(fid, 0):
            self._next_cnp_ns[fid] = now + self.cnp_interval_ns
            trigger = packet.packet_id if packet.uid is None else packet.uid
            cnp = Packet(
                self.env.now, 64, trigger,
                src=packet.dst, dst=packet.src, flow_id=fid,
            )
            cnp.kind = "dcqcn_cnp"
            self.cnps_sent += 1
            self.out.put(cnp)
        return self._accepted


class DCQCNSource:
    """Pace a finite byte flow with a fresh DCQCN controller, without retries.

    Times are absolute seconds on the Flow, with an optional exclusive
    finish_time. The first tick at start_time already earns one interval's
    credit. Yield action to wait until the last send or the last allowed
    tick. The host may still have packets queued then. Pass sink= to
    register both ends and connect the hosts' outputs in both directions.
    """

    def __init__(
        self, env: simpy.Environment, flow: Flow, cc: DCQCN, *, host: Host, mtu: int,
        pacing_interval: float = 1e-6, sink: DCQCNSink | None = None,
    ) -> None:
        if type(flow.size) is not int or flow.size <= 0:
            raise ValueError("DCQCN needs a positive integer flow size in bytes.")
        if type(mtu) is not int or mtu <= 0:
            raise ValueError("mtu must be a positive integer byte count.")
        if flow.start_time is not None and flow.start_time < 0:
            raise ValueError("start_time must be nonnegative.")
        self.pacing_interval_ns = to_ns(pacing_interval)
        if self.pacing_interval_ns <= 0:
            raise ValueError("pacing_interval must round to at least one nanosecond.")

        self.env, self.flow, self.host = env, flow, host
        self.size, self.mtu = flow.size, mtu
        self.congestion_control = cc
        self.out: Any = host.tx
        self.packets_sent = self.bytes_emitted = self.cnps_received = 0
        self._credit = 0
        self._next_ns = max(to_ns(env.now), to_ns(flow.start_time or 0))
        self._finish_ns = None if flow.finish_time is None else to_ns(flow.finish_time)
        host.senders[flow.fid] = self
        if sink is not None:
            sink.host.receivers[flow.fid] = sink
        # Reserve the first token in flow order, even beyond the run's cutoff.
        self._uid = host.next_packet_id()
        self._key = host.origin.draw()
        self.action = env.process(self.run())

    def _pending(self) -> bool:
        return self.bytes_emitted < self.size and (
            self._finish_ns is None or self._next_ns < self._finish_ns
        )

    def _wake_ns(self, cost: int) -> int:
        """Skip only ticks that cannot fund a packet, even with new feedback."""
        when, interval = self._next_ns, self.pacing_interval_ns
        cc = self.congestion_control
        # On a shared card, empty ticks can decide who reserves the next ID.
        if len(self.host.senders) > 1 or self._credit + interval * cc.rate >= cost:
            return when
        # A cut restarts the increase timer. Until its earliest possible
        # firing, a CNP can only cut the rate or clamp it to the minimum.
        rise = cc.next_increase_ns
        if not cc.increase_armed:
            rise = to_ns(self.env.now) + cc.rp_timer_ns
        before = max(0, (rise - when + interval - 1) // interval)
        earn = max(cc.rate, cc.min_rate) * interval
        spare = cost - self._credit - 1  # Equality pays for a packet.
        skip = min(before, spare // earn)
        # After that, allow for an immediate jump to the maximum rate.
        skip += (spare - skip * earn) // (cc.max_rate * interval)
        if self._finish_ns is not None:
            skip = min(skip, (self._finish_ns - when - 1) // interval)
        return when + skip * interval

    def _earn_before(self, bound: int) -> None:
        """Group consecutive ticks at one rate, stopping before feedback."""
        cc = self.congestion_control
        interval = self.pacing_interval_ns
        while self._next_ns < bound:
            cc.materialize(self._next_ns + 1)
            end = bound
            if cc.decrease_pending:
                end = min(end, cc.next_decrease_ns)
            if cc.increase_armed:
                end = min(end, cc.next_increase_ns)
            ticks = (end - self._next_ns + interval - 1) // interval
            self._credit += ticks * interval * cc.rate
            self._next_ns += ticks * interval

    def run(self) -> Generator[ScheduledEvent, None, None]:
        """Spend credit after same-time CNPs and before the host chooses a frame."""
        cc = self.congestion_control
        while self._pending():
            size = min(self.mtu, self.size - self.bytes_emitted)
            # Credit is bit/s times ns, so a byte costs 8 * 10^9 quanta.
            cost = size * 8 * NS_PER_SECOND
            when = self._wake_ns(cost)
            yield ScheduledEvent(self.env, when, TIMER, self._key)
            self._earn_before(when + 1)
            packet = None
            if self._credit >= cost:
                self._credit -= cost
                packet = Packet(
                    self.env.now, size, self._uid, src=self.flow.src,
                    dst=self.flow.dst, flow_id=self.flow.fid,
                )
                packet.uid = self._uid
                packet.ect = True
                self.packets_sent += 1
                self.bytes_emitted += size
            if self._pending():
                self._key = self.host.origin.draw()
                if packet is not None:
                    self._uid = self.host.next_packet_id()
            else:
                cc.advance(when)
            if packet is not None:
                self.out.put(packet)

    def put(self, packet: Packet) -> None:
        """Count late CNPs too, leaving the completed controller frozen."""
        self.cnps_received += 1
        if self._pending():
            now = to_ns(self.env.now)
            self._earn_before(now)
            self.congestion_control.on_feedback(now)
