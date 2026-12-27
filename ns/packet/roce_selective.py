"""Selective retransmission from Ultra Ethernet 1.0.2, §§3.5.11–12.

Like Days' executor/src/roce_selective.rs, this applies the rules to a
RoCE flow with one fixed timeout per flow and no packet trimming.
"""

from bisect import insort
from collections import deque
from collections.abc import Hashable
from math import isfinite
from typing import Any

import simpy

from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.sink import PacketSink
from ns.utils.schedule import to_ns


class SelectiveAck(Packet):
    """The triggering byte PSN is packet_id. The 64 SACK bits name byte PSNs."""

    kind = "roce_selective_ack"
    sack: frozenset[int] = frozenset()


class SelectiveRoCESink(PacketSink):
    """Remember out-of-order packets and ACK every arrival within the window."""

    def __init__(
        self, env: simpy.Environment, *, host: Host, size: int, mtu: int,
        reorder_packets: int = 64, ack_size: int = 64,
        rec_arrivals: bool = True, rec_waits: bool = True,
    ) -> None:
        for name, value in (("size", size), ("mtu", mtu)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer byte count.")
        if type(reorder_packets) is not int or not 1 <= reorder_packets <= 32_640:
            raise ValueError("reorder_packets must be an integer from 1 to 32640.")
        if type(ack_size) is not int or ack_size < 32:
            raise ValueError("Selective ack_size must be at least 32 whole bytes.")
        if host.env is not env:
            raise ValueError("The sink and host must share an environment.")
        super().__init__(env, rec_arrivals=rec_arrivals, rec_waits=rec_waits)
        self.host, self.size, self.mtu = host, size, mtu
        self.reorder_packets, self.ack_size = reorder_packets, ack_size
        self.out: Any = host.tx
        self.bytes_delivered = 0
        self._buffered: set[int] = set()
        self._bound = False

    def put(self, packet: Packet) -> simpy.Event:
        """Close the contiguous prefix, then report a slice containing the trigger."""
        psn, mtu = packet.packet_id, self.mtu
        if (not 0 <= psn < self.size or psn % mtu
                or packet.size != min(mtu, self.size - psn)):
            raise ValueError("Expected an MTU-aligned RoCE frame or the short tail.")
        super().put(packet)
        span = self.reorder_packets * mtu
        if not -span <= psn - self.bytes_delivered < span:
            return self._accepted
        if psn >= self.bytes_delivered:
            self._buffered.add(psn)
            while self.bytes_delivered in self._buffered:
                self._buffered.remove(self.bytes_delivered)
                self.bytes_delivered = min(self.size, self.bytes_delivered + mtu)

        reply = SelectiveAck(
            self.env.now, self.ack_size, psn,
            src=packet.dst, dst=packet.src, flow_id=packet.flow_id,
        )
        reply.ack = self.bytes_delivered
        reply.ece = packet.ce
        if self._buffered:
            base = max(self.bytes_delivered, psn - 63 * mtu)
            report = range(base, base + 64 * mtu, mtu)
            reply.sack = frozenset(self._buffered.intersection(report))
        self.out.put(reply)
        return self._accepted


class SelectiveRoCE(RoCEPacketGenerator):
    """Pace new frames and repairs on the same card as Go-back-N.

    Take the MTU and reorder window from the sink. A positive rto in seconds
    times the oldest missing byte. Yield action for True on completion or
    False after retry_limit unsuccessful attempts at the same frontier.
    """

    def __init__(
        self, env: simpy.Environment, flow: Flow, *, host: Host,
        sink: SelectiveRoCESink, rto: float, retry_limit: int = 3,
        rate: float | None = None, window: int = 0, priority: Hashable | None = None,
        cc: DCQCN | None = None, variable_window: bool = False,
    ) -> None:
        if not isinstance(sink, SelectiveRoCESink):
            raise ValueError("Selective RoCE needs a SelectiveRoCESink.")
        if sink.size != flow.size:
            raise ValueError("Both ends must agree on the flow size.")
        if host is sink.host or host.env is not env or sink.host.env is not env:
            raise ValueError("Use two different hosts in the same environment.")
        if not isfinite(rto) or rto <= 0:
            raise ValueError("Selective RoCE needs a positive rto in seconds.")
        if type(retry_limit) is not int or retry_limit <= 0:
            raise ValueError("retry_limit must be a positive integer.")
        for endpoint in (host, sink.host):
            if flow.fid in endpoint.senders or flow.fid in endpoint.receivers:
                raise ValueError(f"Host already has a flow with flow ID {flow.fid}.")
        if sink._bound:
            raise ValueError("Use a fresh selective sink for each flow.")
        super().__init__(
            env, flow, host=host, mtu=sink.mtu, rto=rto, rate=rate, window=window,
            priority=priority, cc=cc, variable_window=variable_window,
        )
        sink.host.receivers[flow.fid] = sink
        sink._bound = True
        self.reorder_packets = sink.reorder_packets
        self.retry_limit, self.retry_count = retry_limit, 0
        self.exhausted = False
        self._acked: set[int] = set()  # Received beyond the first gap.
        self._repairs: deque[int] = deque()  # In increasing PSN order.

    def _window_at(self, rate: int) -> int:
        """Repairs bypass both windows. New frames must fit both."""
        if self._repairs:
            return 0
        limit = self.reorder_packets * self.mtu
        return min(limit, super()._window_at(rate) or limit)

    def _next_psn(self, retry_bytes: int = 0) -> int:
        """Remove the sent repair and skip any acknowledged while waiting."""
        if retry_bytes:
            self._repairs.popleft()
        while self._repairs:
            psn = self._repairs[0]
            if psn >= self.snd_una and psn not in self._acked:
                return psn
            self._repairs.popleft()
        return self.bytes_emitted

    def _acknowledge(self, reply: SelectiveAck, ack: int) -> bool:
        """Even old reports add evidence. A missing bit never withdraws it."""
        trigger = reply.packet_id
        if not 0 <= trigger < self.bytes_emitted or trigger % self.mtu:
            raise ValueError("Selective ACK must name a sent frame.")
        old = self.snd_una
        for psn in (trigger, *reply.sack):
            if old <= psn < self.bytes_emitted:
                self._acked.add(psn)
        while self.snd_una < ack or self.snd_una in self._acked:
            self._acked.discard(self.snd_una)
            self.snd_una = min(self.size, self.snd_una + self.mtu)
        if self.snd_una > old:
            self.retry_count = 0
        return self.snd_una > old

    def _retry(self, target: int | None) -> bool:
        """A NACK names one frame. A timeout queues all the remaining holes."""
        if target is not None and (
            target < self.snd_una or target in self._acked or target in self._repairs
        ):
            return False
        if target is None or target == self.snd_una:
            if self.retry_count == self.retry_limit:
                self.exhausted = True
                self._repairs.clear()
                return False
            self.retry_count += 1
        if target is None:
            sent = range(self.snd_una, self.bytes_emitted, self.mtu)
            self._repairs = deque(psn for psn in sent if psn not in self._acked)
        else:
            insort(self._repairs, target)
        return True

    def _settle(self, restart: bool, feedback: Packet | None = None) -> None:
        now = to_ns(self.env.now)
        self.next_psn = self._next_psn()
        if self.exhausted or self.snd_una == self.size:
            cc = self.congestion_control
            if cc is not None:
                cc.advance(now, inclusive=feedback is None)
                self.rate = cc.rate
            if self.waiting:
                self.waiting = False
                self.host.tx.set_waiting(self)
            if self._pacer is not None:
                self._pacer.cancel()
                self._pacer = None
            self.action.succeed(not self.exhausted)
        else:
            self._decide(now, feedback=feedback)
        if self.exhausted or self.snd_una == self.bytes_emitted:
            assert self.timer is not None
            self.timer.cancel()
        elif restart:
            self._restart()
        self.host.tx.reconsider()

    def _timeout(self, _: int) -> None:
        self.timeouts += 1
        self._settle(self._retry(None))

    def put(self, packet: Packet) -> None:
        """Restart the timeout only for cumulative progress or a new repair."""
        if self.action.triggered:
            return
        ack = packet.ack
        if (ack is None or not 0 <= ack <= self.bytes_emitted
                or (ack != self.size and ack % self.mtu)):
            raise ValueError("Selective feedback must refer to sent whole frames.")
        if isinstance(packet, SelectiveAck):
            restart = self._acknowledge(packet, ack)
        elif packet.kind == "roce_selective_nack" and ack < self.bytes_emitted:
            restart = self._retry(ack)
        else:
            raise ValueError("Expected a selective RoCE ACK or targeted NACK.")
        self._settle(restart, packet)
