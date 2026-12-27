"""Unreliable DCQCN, Zhu et al., SIGCOMM 2015, §3.

DCQCN is congestion control for data center networks. The sender has a rate in
bits/s, not a window. Switches mark packets when their queues grow. For a marked
packet, the receiver sends back a congestion notification packet (CNP), and the
sender lowers its rate; without CNPs the rate climbs again. The paper calls the
sender the reaction point and the receiver the notification point. "Unreliable"
means that lost data is not sent again.

Days, a simulator written in Rust, uses the Mellanox reaction point (the rules
of Mellanox network cards, in `ns/flow/dcqcn.py`) and a discrete pacing clock.
Each tick earns credit at the current rate and can send at most one packet.
"Credit" is the number of bits the sender is allowed to send. A packet leaves
when the saved credit covers all of it, so a low rate means many ticks between
packets. The notification point spaces CNPs independently for each flow.
"""

from collections.abc import Generator, Hashable
from typing import Any

import simpy

from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.utils.schedule import (
    NS_PER_SECOND,
    TIMER,
    ScheduledEvent,
    serialization_ns,
    to_ns,
)


class DCQCNSink(PacketSink):
    """Report marked arrivals with a 64-byte CNP through the receiving host.

    The interval is in seconds. Zero sends a CNP for every marked packet.
    All data, including a packet that earns no CNP, counts in PacketSink.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    host: Host
        the receiving machine, which sends the CNPs.
    cnp_interval: float
        the least time in seconds between two CNPs of one flow. Defaults to 0.
    rec_arrivals, rec_waits: bool
        what to record, as in `PacketSink`. Both default to True.
    """

    def __init__(
        self,
        env: simpy.Environment,
        *,
        host: Host,
        cnp_interval: float = 0,
        rec_arrivals: bool = True,
        rec_waits: bool = True,
    ) -> None:
        if cnp_interval < 0:
            raise ValueError("cnp_interval must be nonnegative.")
        super().__init__(env, rec_arrivals=rec_arrivals, rec_waits=rec_waits)

        # CNPs leave through the host's transmit queue.
        self.host = host
        self.out: Any = host.tx

        self.cnp_interval_ns = to_ns(cnp_interval)
        self.cnps_sent = 0

        # For each flow, the earliest nanosecond at which it may get a CNP again.
        self._next_cnp_ns: dict[Hashable, int] = {}

    def put(self, packet: Packet) -> simpy.Event:
        """Echo the triggering packet's ID when its flow can send a CNP."""
        super().put(packet)
        fid = packet.flow_id
        now = to_ns(self.env.now)

        # Only a marked packet (CE, "congestion experienced") earns a CNP.
        if packet.ce and now >= self._next_cnp_ns.get(fid, 0):
            self._next_cnp_ns[fid] = now + self.cnp_interval_ns
            trigger = packet.packet_id if packet.uid is None else packet.uid

            # A 64-byte packet that travels back from destination to source.
            cnp = Packet(
                self.env.now,
                64,
                trigger,
                src=packet.dst,
                dst=packet.src,
                flow_id=fid,
            )

            # This kind goes ahead of data in the host's transmit queue.
            cnp.kind = "dcqcn_cnp"
            cnp.spray_value = packet.spray_value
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

    With ``pacing_interval=None``, one tick spans the time to send an MTU at
    ``cc.max_rate``, rounded up to whole nanoseconds. The source sends at most
    one packet per tick, so a longer interval in seconds caps the rate at
    ``8 * mtu / pacing_interval`` bits/s.

    The gap between packets is therefore a whole number of ticks. With the
    default tick, a rate of half `max_rate` sends on about every second tick.
    Rates in between alternate between shorter and longer gaps, and the leftover
    credit makes the average come out right.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    flow: Flow
        `size` in bytes (a positive integer), `start_time` and `finish_time` in
        seconds, and the `fid`, `src` and `dst` of the packets.
    cc: DCQCN
        the controller that holds the rate in bits/s. Use one per flow.
    host: Host
        the sending machine.
    mtu: int
        largest packet size in bytes (maximum transmission unit).
    pacing_interval: float or None
        length of a tick in seconds. Defaults to None, described above.
    sink: DCQCNSink or None
        if given, it is registered to receive this flow. Defaults to None.
    """

    def __init__(
        self,
        env: simpy.Environment,
        flow: Flow,
        cc: DCQCN,
        *,
        host: Host,
        mtu: int,
        pacing_interval: float | None = None,
        sink: DCQCNSink | None = None,
    ) -> None:
        if type(flow.size) is not int or flow.size <= 0:
            raise ValueError("DCQCN needs a positive integer flow size in bytes.")
        if type(mtu) is not int or mtu <= 0:
            raise ValueError("mtu must be a positive integer byte count.")
        if flow.start_time is not None and flow.start_time < 0:
            raise ValueError("start_time must be nonnegative.")

        # The length of a tick in nanoseconds.
        if pacing_interval is None:
            self.pacing_interval_ns = serialization_ns(mtu, cc.max_rate)
        else:
            self.pacing_interval_ns = to_ns(pacing_interval)
        if self.pacing_interval_ns <= 0:
            raise ValueError("pacing_interval must round to at least one nanosecond.")

        self.env, self.flow, self.host = env, flow, host

        # Bytes to send in all, and at most per packet.
        self.size, self.mtu = flow.size, mtu

        self.congestion_control = cc
        self.out: Any = host.tx

        # Counters for the user to read.
        self.packets_sent = self.bytes_emitted = self.cnps_received = 0

        # Saved credit, in units of 1e-9 bit (bits/s times nanoseconds).
        self._credit = 0

        # The next tick and the finish time (None: never), in nanoseconds.
        self._next_ns = max(to_ns(env.now), to_ns(flow.start_time or 0))
        self._finish_ns = None if flow.finish_time is None else to_ns(flow.finish_time)

        # Register both ends, so that the hosts can deliver data and CNPs.
        host.senders[flow.fid] = self
        if sink is not None:
            sink.host.receivers[flow.fid] = sink

        # Reserve the first token in flow order, even beyond the run's cutoff.
        self._uid = host.next_packet_id()

        # The event key of the next tick, which orders it among tied events.
        self._key = host.origin.draw()
        self.action = env.process(self.run())

    def _pending(self) -> bool:
        """Whether there are bytes left and another tick before the finish."""
        return self.bytes_emitted < self.size and (
            self._finish_ns is None or self._next_ns < self._finish_ns
        )

    def run(self) -> Generator[ScheduledEvent]:
        """Spend credit after same-time CNPs and before the host chooses a frame."""
        cc = self.congestion_control
        while self._pending():
            when = self._next_ns

            # The TIMER priority runs after packet deliveries at this instant
            # and before the host's service choice.
            yield ScheduledEvent(self.env, when, TIMER, self._key)

            # Account at this tick's rate before a monitor can advance it again.
            # (`materialize` applies the rate changes due up to and including
            # this tick.)
            cc.materialize(when + 1)

            # Earn one tick's worth of credit.
            self._credit += cc.rate * self.pacing_interval_ns
            self._next_ns += self.pacing_interval_ns

            size = min(self.mtu, self.size - self.bytes_emitted)

            # Credit is bit/s times ns, so a byte costs 8 * 10^9 quanta.
            cost = size * 8 * NS_PER_SECOND
            packet = None

            # Send one packet if the credit covers it. Any surplus is kept.
            if self._credit >= cost:
                self._credit -= cost
                packet = Packet(
                    self.env.now,
                    size,
                    self._uid,
                    src=self.flow.src,
                    dst=self.flow.dst,
                    flow_id=self.flow.fid,
                )
                packet.uid = self._uid

                # ECN-capable: switches may mark it instead of dropping it.
                packet.ect = True
                self.packets_sent += 1
                self.bytes_emitted += size

            # Draw the next tick's key, and the next packet's ID if this one was
            # used. After the last tick, settle the controller's timers instead,
            # which leaves its rate as it is now.
            if self._pending():
                self._key = self.host.origin.draw()
                if packet is not None:
                    self._uid = self.host.next_packet_id()
            else:
                cc.advance(when)

            if packet is not None:
                self.out.put(packet)

    def put(self, packet: Packet) -> None:
        """Count late CNPs too, leaving the completed controller frozen.

        The host calls this when a CNP of this flow arrives.
        """
        self.cnps_received += 1
        if self._pending():
            self.congestion_control.on_feedback(to_ns(self.env.now))
