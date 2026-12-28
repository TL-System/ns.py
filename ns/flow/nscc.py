"""NSCC, the network-signal congestion control of Ultra Ethernet 1.1 (section 3.6.13).

A sender keeps a window of bytes. Every ACK carries two signals of congestion:
the ECN mark of the packet that it answers, and its round trip, from which the
sender takes the time spent in queues. Together they choose one of four
reactions:

                      | delay below the target      | delay at the target or above
    ------------------+-----------------------------+-----------------------------
    packet not marked | proportional increase:      | fair increase:
                      | the less delay, the more    | the same for every flow
    ------------------+-----------------------------+-----------------------------
    packet marked     | nothing: the queue is short | multiplicative decrease,
                      | again                       | once per round trip

Two more rules handle the extremes. "Fast increase" opens the window quickly
when a whole window of bytes saw no delay at all. "Quick adapt" sets the window
to what has arrived in the last round trip, when packets are trimmed (see
`ns.scheduler.trim`) or the delay is very long and little has arrived.

A flow starts with the largest window, 1.5 times the bandwidth-delay product,
because most flows are short.

All values are whole numbers of bytes and nanoseconds, and every division rounds
down. `alpha_q16` and `avg_delay_q16` count units of 1/65536. The names of the
variables follow table 3-98 of the specification.

`ns.packet.roce_generator.SelectiveRoCE` calls the methods and obeys
`can_send`.
"""

# The integer that stands for 1 in `alpha_q16` and `avg_delay_q16`.
Q16 = 1 << 16

# A delay below this counts as no delay at all.
NEAR_ZERO_NS = 1000

# The receiver counts bytes in units of this size.
UNIT = 256

# What a sender keeps of a packet on its way: when its last copy left, in ns, and
# how often it was sent again: 0, 1, or 2 for "more than once".
type Record = tuple[int, int]


def received_units(received_bytes: int) -> int:
    """`Rcvd_Bytes` of an ACK: all accepted bytes, in units of 256, rounded up."""
    return (received_bytes + UNIT - 1) // UNIT


def rtt_ns(record: Record, now: int, service_ns: int, retransmission: bool) -> int | None:
    """Return the round trip, or None if it is not clear which copy is answered.

    `retransmission` says whether the copy that is answered was sent again. Section 3.6.13.6,
    `calculate_rtt`.
    """
    sent_ns, resends = record
    if (resends, retransmission) not in ((0, False), (1, True)):
        return None
    return max(0, now - sent_ns - service_ns)


def decreased(cwnd: int, average_ns: int, target_ns: int) -> int:
    """The window times 1 - 0.8 * (average - target) / average, but at least half of it."""
    return max(cwnd * (average_ns + 4 * target_ns) // (5 * average_ns), cwnd // 2)


class NSCC:
    """The congestion window of one `SelectiveRoCE` flow. Use a new one for each flow.

    Parameters
    ----------
    base_rtt_ns: int
        round trip in ns of a full packet on the longest path without queues, from
        the start of the data packet to the arrival of its ACK. Better too long
        than too short: shorter samples lower it, but nothing raises it.
    target_qdelay_ns: int or None
        the target of the queueing delay in ns. None (the default) means the base
        round trip, or 3/4 of it if switches trim packets.
    qa_threshold_ns: int or None
        a longer delay starts quick adapt, in ns. None (the default) means 4 base
        round trips, or no such limit if switches trim packets.
    """

    def __init__(
        self,
        base_rtt_ns: int,
        *,
        target_qdelay_ns: int | None = None,
        qa_threshold_ns: int | None = None,
    ) -> None:
        for name, value, limit in (
            ("base_rtt_ns", base_rtt_ns, 1 << 32),
            ("target_qdelay_ns", target_qdelay_ns, 1 << 32),
            ("qa_threshold_ns", qa_threshold_ns, 1 << 64),
        ):
            if value is not None and (type(value) is not int or not 1 <= value < limit):
                raise ValueError(f"{name} must be a whole number from 1 to {limit - 1}.")
        self.base_rtt_ns = self.config_base_rtt_ns = base_rtt_ns
        self._target = target_qdelay_ns
        self._qa_threshold = qa_threshold_ns
        self.link_rate = 0

    def start(self, link_rate: int, mtu: int, now: int, *, trimming: bool) -> None:
        """Compute the parameters and open the largest window.

        `link_rate` in bits/s is the slower one of the links of the two hosts,
        `mtu` the bytes of a full packet, and `now` the start of the flow in ns.
        """
        if self.link_rate:
            raise ValueError("Use a new NSCC controller for each flow.")
        self.link_rate, self.mtu = link_rate, mtu
        rtt = self.config_base_rtt_ns

        # Section 3.6.13.3, "Setting parameters".
        self.target_ns = self._target or (3 * rtt // 4 if trimming else rtt)
        self.qa_threshold_ns = self._qa_threshold or (None if trimming else 4 * rtt)

        # The gains, relative to a reference network of 100 Gbit/s and 12 us, whose
        # bandwidth-delay product is 150,000 bytes.
        self.bdp = link_rate * rtt // 8_000_000_000
        self.fi = mtu * self.bdp // 30_000
        self.alpha_q16 = Q16 * mtu * self.bdp // 450_000_000
        self.eta = mtu * self.bdp // 1_000_000

        # The increase is applied after so many bytes, or after one base round trip.
        self.adjust_bytes = 8 * mtu

        # The window and the bytes on their way. The receiver rounds up what it
        # counts, so `inflight` can fall a little below zero.
        self.cwnd = self.max_wnd = self._max_window(rtt)
        if self.max_wnd >= 1 << 32:
            raise ValueError("The largest NSCC window must stay below 2**32 bytes.")
        self.inflight = 0

        # Bytes that arrived since quick adapt last looked, and since the window
        # was last adjusted.
        self.achieved_bytes = self.received_bytes = 0

        # Fast increase: bytes in a row without delay, and whether it is on.
        self.fi_count = 0
        self.increase_mode = False

        # Quick adapt: whether a packet was trimmed, the end of the interval (0
        # before the first look), and the bytes on their way when it last acted.
        self.trigger_qa = False
        self.qa_end_ns = 0
        self.bytes_to_ignore = self.bytes_ignored = 0

        # The increase that waits to be applied, in bytes times bytes of window.
        self.inc_bytes = 0
        self.last_adjust_ns = self.last_dec_ns = now

        # The average queueing delay, and the count of the latest ACK.
        self.avg_delay_q16 = 0
        self.prev_rcvd_units = 0

    def release(self, now: int) -> None:
        """Count the times from `now`, when a message of a collective may start."""
        self.last_adjust_ns = self.last_dec_ns = now

    # What the sender calls (section 3.6.13.5)

    def can_send(self) -> bool:
        """Whether a full packet fits into the window (`CanSend`)."""
        return self.inflight + self.mtu <= self.cwnd

    def on_send(self, size: int) -> None:
        """A packet leaves, new or sent again (`OnSend`)."""
        self.inflight += size

    def on_unmark(self, size: int) -> None:
        """Packets that were taken for lost are acknowledged before they were sent again.

        Their bytes left `inflight` with the loss, and the ACK takes them out a second time.
        """
        self.inflight += size

    def on_ack(
        self,
        now: int,
        units: int,
        marked: bool,
        retransmission: bool,
        service_ns: int,
        record: Record | None,
    ) -> None:
        """React to an ACK (`OnACK`).

        `units` is what the receiver has counted in all, `service_ns` the time that the ACK waited
        at the receiver. `record` belongs to the packet that is answered, or is None if that packet
        was acknowledged before.
        """

        # An ACK that was overtaken says nothing new about the bytes.
        newly = max(0, units - self.prev_rcvd_units) * UNIT
        self.prev_rcvd_units = max(self.prev_rcvd_units, units)
        self.inflight -= newly
        self.bytes_ignored += newly
        self.received_bytes += newly
        self.achieved_bytes += newly

        rtt = None if record is None else rtt_ns(record, now, service_ns, retransmission)
        if rtt is None:
            return
        self._update_base_rtt(rtt)
        delay = rtt - self.base_rtt_ns
        self._update_delay(delay)
        if self._quick_adapt(now, False, marked, delay):
            return

        # The four cases of the table above.
        if delay >= self.target_ns:
            if marked:
                self._multiplicative_decrease(now)
            else:
                self.inc_bytes += self.fi * newly
        elif not marked:
            self._proportional_increase(newly, delay)

        late = now - self.last_adjust_ns >= self.config_base_rtt_ns
        if late or self.received_bytes > self.adjust_bytes:
            self._fulfill(now, late)

    def on_nack(self, now: int, size: int, retransmission: bool, record: Record) -> None:
        """React to a packet that a switch trimmed (`OnNACK`). `size` is its size before that."""
        self.inflight -= size
        rtt = rtt_ns(record, now, 0, retransmission)
        if rtt is not None:
            self._update_base_rtt(rtt)

        # The delay is unknown but long: count one base round trip.
        self._update_delay(self.config_base_rtt_ns)
        self.bytes_ignored += size
        self.trigger_qa = True
        if not self._quick_adapt(now, True, True, 0):
            self.cwnd = max(self.cwnd - size, self.mtu)

    def on_inferred_loss(self, size: int) -> None:
        """React to a packet that a timeout takes for lost (`OnInferredLoss`)."""
        self.cwnd = max(self.cwnd - size, self.mtu)
        self.bytes_ignored += size
        self.inflight -= size

    # The functions that they use (section 3.6.13.6)

    def _max_window(self, rtt: int) -> int:
        """1.5 bandwidth-delay products, and at least one packet."""
        return max(self.mtu, 3 * self.link_rate * rtt // 16_000_000_000)

    def _update_base_rtt(self, rtt: int) -> None:
        if rtt < self.base_rtt_ns:
            self.base_rtt_ns = rtt
            self.max_wnd = self._max_window(rtt)

    def _update_delay(self, delay: int) -> None:
        """Each sample has the weight 1/80 in the average."""
        self.avg_delay_q16 = (79 * self.avg_delay_q16 + Q16 * delay) // 80

    def _fast_increase(self, newly: int, delay: int) -> None:
        """Grow by a part of the new bytes, once a whole window saw no delay."""
        if delay >= NEAR_ZERO_NS:
            self.fi_count = 0
            self.increase_mode = False
            return
        self.fi_count += newly
        self.increase_mode = self.increase_mode or self.fi_count > self.cwnd
        if self.increase_mode:
            self.cwnd = min(self.cwnd + newly * self.bdp // 600_000, self.max_wnd)

    def _proportional_increase(self, newly: int, delay: int) -> None:
        self._fast_increase(newly, delay)
        if not self.increase_mode:
            self.inc_bytes += self.alpha_q16 * newly * (self.target_ns - delay) // Q16

    def _multiplicative_decrease(self, now: int) -> None:
        """Cut the window if the average delay is long too, once per round trip."""
        self.increase_mode = False
        self.fi_count = 0
        average = self.avg_delay_q16 // Q16
        if average > self.target_ns and now - self.last_dec_ns > self.base_rtt_ns:
            self.cwnd = max(decreased(self.cwnd, average, self.target_ns), self.mtu)
            self.last_dec_ns = now

    def _quick_adapt(self, now: int, loss: bool, marked: bool, delay: int) -> bool:
        """Set the window to what has arrived, if packets are lost and little has arrived.

        Return whether the reaction to this packet ends here: the window was set, or the packet was
        on its way when it was last set.
        """
        if marked and self.bytes_ignored < self.bytes_to_ignore:
            self.inc_bytes = self.received_bytes = 0
            return True
        if now < self.qa_end_ns:
            return False

        # The first look only starts the first interval.
        first = self.qa_end_ns == 0
        achieved, self.achieved_bytes = self.achieved_bytes, 0
        self.qa_end_ns = now + self.base_rtt_ns + self.target_ns
        very_late = self.qa_threshold_ns is not None and delay > self.qa_threshold_ns
        if first or not (self.trigger_qa or loss or very_late) or achieved >= self.max_wnd // 8:
            return False
        self.cwnd = max(achieved, self.mtu)
        self.bytes_to_ignore = max(0, self.inflight)
        self.bytes_ignored = 0
        self.trigger_qa = False
        self.inc_bytes = self.received_bytes = 0
        return True

    def _fulfill(self, now: int, late: bool) -> None:
        """Apply the increase that has gathered. `late`: a round trip has passed since the last."""
        self.cwnd += self.inc_bytes // self.cwnd
        if late:
            self.cwnd += self.eta
            self.last_adjust_ns = now
        self.cwnd = min(self.cwnd, self.max_wnd)
        self.inc_bytes = self.received_bytes = 0
