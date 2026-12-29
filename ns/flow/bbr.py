"""The rules of BBR version 3, in whole bytes, nanoseconds and bytes per second.

Reno and CUBIC send more and more until a packet is lost. BBR ("bottleneck bandwidth and round-trip
propagation time") measures instead. From the acknowledgments it estimates the bandwidth of the
slowest link (`max_bw`) and the round-trip time without queues (`min_rtt_ns`). Their product, the BDP
(bandwidth-delay product), is the data that fills the path without a queue. BBR sends at about the
measured bandwidth, one packet at a time, and keeps about one BDP in flight, at most two.

Neither value can be seen all the time: more bandwidth shows only if the flow sends faster, and the
true round trip only if it sends less. So BBR goes through these states:

    startup    double the rate in each round trip, until the bandwidth stops growing
    drain      send slowly until the queue that startup built is empty
    down       ProbeBW_DOWN: a little slower than the bandwidth, to leave room for others
    cruise     ProbeBW_CRUISE: at the bandwidth, for most of the time
    refill     ProbeBW_REFILL: at the bandwidth for one round trip, without the limits of recent losses
    up         ProbeBW_UP: 25% faster, to find out whether there is more
    probe_rtt  at least once in 10 s: half a BDP for 200 ms, to measure the round trip again

Losses matter too. If more than 2% are lost while the flow probes, `inflight_longterm` remembers how
much was in flight. Losses at other times lower the "short-term" bounds, which refill forgets.

Everything follows draft-ietf-ccwg-bbr-07, "BBR Congestion Control" (IETF, November 2026), and the
section numbers are those of this document. Its pseudocode names most methods and attributes here. The
scoreboard, the recovery and the timer are those of TCP with SACK (`ns/flow/sack.py`).

This module only decides. `SackTCP` in `ns/packet/tcp_sack.py` sends the packets and runs the timers.
"""

from dataclasses import dataclass
from typing import Literal, NamedTuple

from ns.flow.cc import TCPReno
from ns.flow.sack import MAX_RTO_NS, Range, SackSender, Segment, beyond, byte_count, is_lost, update
from ns.utils.schedule import NS_PER_SECOND, to_ns
from ns.utils.splitmix import mix

# "Infinity": no bound below reaches it.
INF = 2**64 - 1

MILLISECOND = 1_000_000

# BBR.MinRTTFilterLen and BBR.ProbeRTTDuration (§2.16).
MIN_RTT_FILTER_NS = 10 * NS_PER_SECOND
PROBE_RTT_NS = 200 * MILLISECOND

# BBR.StartupFullLossCnt (§2.13), and BBR.ExtraAckedFilterLen in round trips (§2.12).
STARTUP_FULL_LOSSES = 6
EXTRA_ACKED_ROUNDS = 10

# The largest number of round trips between two probes for bandwidth (§5.3.3.8).
MAX_PROBE_ROUNDS = 63

# The upper limit of C.send_quantum, "64 KBytes" (§5.6.3).
MAX_QUANTUM = 65_536

# The pacing clock counts in 1/1024 ns. At 400 Gbit/s a packet of 1,000 bytes takes 20 ns, so an error of
# up to 1 ns for each would be more than the 1% by which BBR stays below the bandwidth.
TICKS = 1024

type State = Literal["startup", "drain", "down", "cruise", "refill", "up", "probe_rtt"]


class Gains(NamedTuple):
    """How fast and how much to send in a state, in hundredths of the bandwidth and of the BDP."""

    pacing: int
    cwnd: int


# The table of §5.6.1.
GAINS: dict[State, Gains] = {
    "startup": Gains(277, 200),
    "drain": Gains(50, 200),
    "down": Gains(90, 200),
    "cruise": Gains(100, 200),
    "refill": Gains(100, 200),
    "up": Gains(125, 225),
    "probe_rtt": Gains(100, 50),
}


def _divide_up(a: int, b: int) -> int:
    return (a + b - 1) // b


def is_inflight_too_high(lost: int, tx_in_flight: int) -> bool:
    """IsInflightTooHigh (§5.5.10.2): was more than 2% of what was in flight lost?"""
    return 100 * lost > 2 * tx_in_flight


def inflight_at_loss(tx_in_flight: int, lost: int, size: int) -> int:
    """InflightAtLoss (§5.5.10.2): how much was in flight when the loss passed 2%.

    `lost` includes this packet of `size` bytes, and `tx_in_flight` too. With x bytes in flight and l
    lost before it, the draft computes x + (0.02 x - l) / 0.98, which is (x - l) / 0.98.
    """
    before, lost_before = tx_in_flight - size, lost - size
    return 100 * max(0, before - lost_before) // 98


def window_max(samples: list[Range], now: int, value: int, length: int) -> list[Range]:
    """Add a sample to a windowed maximum over `length` round trips, this one included.

    The list has the largest value of each round trip as (round trip, value), the latest first.
    """
    kept = [(time, v) for time, v in samples if now < time + length]
    if kept and kept[0][0] == now:
        value = max(value, kept.pop(0)[1])
    return [(now, value), *kept]


@dataclass(frozen=True, slots=True)
class BBR:
    """The settings of a flow with BBR version 3. Give them to `SackTCP` as its congestion control.

    The draft fixes all other values.

    Parameters
    ----------
    mss: int
        bytes of data in a full segment. Defaults to 1448.
    initial_rtt: float or None
        the round-trip time in seconds, if it is known before the first packet, as after a handshake.
        It sets the first pacing rate. Defaults to None: the draft then assumes 1 ms, which is slow on
        a short path.
    seed, key: int
        fix the random time between two probes for bandwidth. Give each flow its own `key`; for a Days
        replay pass its `spray_flow_key`. Both default to 0.
    """

    mss: int = 1448
    initial_rtt: float | None = None
    seed: int = 0
    key: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.mss, bool) or not isinstance(self.mss, int) or self.mss < 1:
            raise ValueError("mss must be a positive integer.")
        if self.initial_rtt is not None and to_ns(self.initial_rtt) < 1:
            raise ValueError("initial_rtt must be at least one nanosecond.")

    @property
    def initial_cwnd(self) -> int:
        """C.InitialCwnd: equation (1) of RFC 6928, section 2."""
        return min(10 * self.mss, max(2 * self.mss, 14_600))


@dataclass(slots=True)
class SentPacket:
    """The state of a packet (P, §4.1.2.1.2) when its bytes were last sent.

    Sending the bytes again replaces it. It goes once they are acknowledged, cumulatively or by SACK.
    """

    start: int
    stop: int
    send_ns: int
    first_send_ns: int
    delivered_ns: int
    delivered: int
    lost: int
    tx_in_flight: int
    app_limited: bool
    again: bool = False

    # Its last transmission is taken for lost, so it is not in flight.
    is_lost: bool = False

    @property
    def size(self) -> int:
        return self.stop - self.start


@dataclass(slots=True)
class RateSample:
    """What one ACK tells about the delivery rate (RS, §4.1.2.1.3).

    Without `has_data` the ACK delivered nothing new, and all other fields are empty.
    """

    has_data: bool = False
    newly_acked: int = 0
    rtt_ns: int | None = None
    prior_delivered: int = 0
    prior_lost: int = 0
    tx_in_flight: int = 0
    app_limited: bool = False
    send_elapsed_ns: int = 0
    ack_elapsed_ns: int = 0
    last_acked: int = 0
    delivered: int = 0
    lost: int = 0

    # In bytes per second, or 0 without a valid sample.
    delivery_rate: int = 0


class BBRSender(SackSender):
    """Decide what a TCP sender with BBR sends, and when.

    `begin`, `on_ack`, `on_timeout` and `on_tick` return the segments to send now, at most one. Then
    `departure_ns` says when pacing lets the next one leave, and `timer_ns` when the retransmission
    timer expires. The attributes of `SackSender` keep their meaning, and `min_rtt_ns` is BBR.min_rtt.

    Every segment is a whole packet: `mss` bytes, or the rest at the end of the flow.
    """

    def __init__(self, total: int, cc: BBR) -> None:
        # Of this controller, BBR uses only the window and the fields for the recovery.
        super().__init__(total, TCPReno(mss=cc.mss, cwnd=cc.initial_cwnd))
        self.settings = cc
        known = INF if cc.initial_rtt is None else to_ns(cc.initial_rtt)

        # The packets that were sent and not acknowledged, by their first byte and in ascending order.
        self.packets: dict[int, SentPacket] = {}

        # The connection (C, §§2.2, 2.4, 4.1.2.1.1). `app_limited` is the value of `delivered` at which
        # the time without enough data has passed, or 0. `cwnd_limited` is the same for a full window.
        self.delivered = self.lost = self.inflight = 0
        self.delivered_ns = self.first_send_ns = 0
        self.app_limited = self.cwnd_limited = 0
        self.connection_min_rtt_ns = known
        self.pacing_rate = 0
        self.send_quantum = 0
        self.next_send_ticks = 0

        # The state, and the packet-timed round trips (§5.5.1).
        self.state: State = "startup"
        self.round_count = self.next_round_delivered = 0
        self.round_start = False
        self.idle_restart = False
        self.drain_start_round = 0

        # The bandwidth (§5.5.5): the largest samples of the last ProbeBW cycle and of this one.
        self.max_bw = self.bw = 0
        self._bw_filter = [0, 0]

        # The round trip and ProbeRTT (§5.3.4).
        self.min_rtt_ns = known
        self.min_rtt_stamp_ns = 0
        self.min_rtt_expired = False
        self.probe_rtt_cwnd = INF
        self.probe_rtt_done_ns: int | None = None
        self.probe_rtt_round_done = False

        # What losses have taught: for long, and until the next refill (§5.5.10).
        self.inflight_longterm = INF
        self.bw_shortterm = self.inflight_shortterm = INF
        self.bw_latest = self.inflight_latest = 0
        self.loss_round_delivered = 0
        self.loss_round_start = self.is_loss_in_round = False
        self.loss_events_in_round = 0
        self.prior_cwnd = 0

        # How much more arrives than the bandwidth explains (§5.5.9).
        self.extra_acked = 0
        self.extra_acked_start_ns = self.extra_acked_delivered = 0
        self._extra_acked_filter: list[Range] = []

        # Is the pipe full (§5.3.1.2)?
        self.full_bw_reached = self.full_bw_now = False
        self.full_bw = self.full_bw_count = 0

        # Probing for bandwidth (§5.3.3).
        self.is_bw_probe_stopping = self.check_probe_loss = False
        self.prev_probe_too_high = self.prev_probe_precautionary = False
        self.bw_probe_up_acked = self.bw_probe_up_rounds = 0
        self.probe_up_acked_per_inc = INF
        self.rounds_since_probe_up = 0
        self.bw_probe_wait_ns = self.cycle_stamp_ns = 0
        self._picks = 0

    @property
    def cwnd(self) -> int:
        """C.cwnd, the most bytes in flight."""
        return self.control.window

    @cwnd.setter
    def cwnd(self, value: int) -> None:
        self.control.cc.cwnd = value

    @property
    def in_loss_recovery(self) -> bool:
        """InLossRecovery (): in a fast recovery, or before the end of a timeout's recovery."""
        return self.mode != "ordinary"

    @property
    def in_probe_bw(self) -> bool:
        """IsInAProbeBWState ()."""
        return self.state in ("down", "cruise", "refill", "up")

    # Volumes (§5.6.4.2)

    @property
    def min_pipe_cwnd(self) -> int:
        """BBR.MinPipeCwnd (§2.8)."""
        return 4 * self.smss

    def _bdp(self, bw: int) -> int:
        """The BDP for a bandwidth.

        It is rounded up, because the rate was rounded down: a volume that arrives in one round trip
        then gives the same volume again.
        """
        return 0 if self.min_rtt_ns == INF else _divide_up(bw * self.min_rtt_ns, NS_PER_SECOND)

    @property
    def bdp(self) -> int:
        """BBR.bdp."""
        return self._bdp(self.bw)

    def bdp_multiple(self, bw: int, gain: int) -> int:
        """BDPMultiple () for a gain in hundredths."""
        if self.min_rtt_ns == INF:
            return self.settings.initial_cwnd
        return gain * self._bdp(bw) // 100

    def quantization_budget(self, inflight_cap: int) -> int:
        """QuantizationBudget (), with the offload budget of TCP: three send quanta (§5.5.8.1)."""
        cap = max(inflight_cap, 3 * self.send_quantum, self.min_pipe_cwnd)
        return cap + 2 * self.smss if self.state == "up" else cap

    def _one_bdp(self, bw: int) -> int:
        """Inflight (1.0) for a bandwidth."""
        return self.quantization_budget(self.bdp_multiple(bw, 100))

    @property
    def target_inflight(self) -> int:
        """TargetInflight () (§5.3.3.8.3)."""
        return min(self.bdp, self.cwnd)

    @property
    def inflight_with_headroom(self) -> int:
        """InflightWithHeadroom () (§5.3.3.9): leave 15% of the long-term limit to others."""
        limit = self.inflight_longterm
        if limit == INF:
            return INF
        return max(limit - max(self.smss, 15 * limit // 100), self.min_pipe_cwnd)

    @property
    def is_cwnd_limited(self) -> bool:
        """C.is_cwnd_limited: was the window full at some time in the last round trip?"""
        return self.delivered <= self.cwnd_limited

    # When the flow has too little to send (§4.1.2.4)

    def _mark_app_limited(self) -> None:
        """MarkConnectionAppLimited ()."""
        self.app_limited = max(self.delivered + self.inflight, 1)

    def _check_app_limited(self) -> None:
        """CheckIfApplicationLimited (): nothing is left to send, though the window has room."""
        if self.nxt < self.total or self.inflight >= self.cwnd:
            return
        if not any(p.is_lost for p in self.packets.values()):
            self._mark_app_limited()

    # The window before a loss (§5.6.4.4)

    def _save_cwnd(self) -> None:
        """SaveCwnd ()."""
        if self.in_loss_recovery or self.state == "probe_rtt":
            self.prior_cwnd = max(self.prior_cwnd, self.cwnd)
        else:
            self.prior_cwnd = self.cwnd

    def _restore_cwnd(self) -> None:
        """RestoreCwnd ()."""
        self.cwnd = max(self.cwnd, self.prior_cwnd)

    # Resets

    def _start_round(self) -> None:
        """StartRound () (§5.5.1)."""
        self.next_round_delivered = self.delivered

    def _reset_full_bw(self, baseline: int = 0) -> None:
        """ResetFullBW () (§5.3.1.2), and the new baseline that some callers set."""
        self.full_bw = baseline
        self.full_bw_count = 0
        self.full_bw_now = False

    def _reset_short_term_model(self) -> None:
        """ResetShortTermModel () (§5.5.10.3)."""
        self.bw_shortterm = self.inflight_shortterm = INF

    # Entering a state (§5.3.3.9)

    def _start_down(self, now_ns: int) -> None:
        """StartProbeBW_DOWN ()."""
        # ResetCongestionSignals ().
        self.is_loss_in_round = False
        self.loss_events_in_round = 0
        self.bw_latest = self.inflight_latest = 0

        self.probe_up_acked_per_inc = INF
        self._pick_probe_wait()
        self.cycle_stamp_ns = now_ns
        self.is_bw_probe_stopping = True
        self._start_round()
        self.state = "down"

    def _pick_probe_wait(self) -> None:
        """PickProbeWait () (§5.3.3.8.3): the time and the round trips until the next probe.

        Each draw is a hash of the seed, the flow and the number of the draw.
        """

        def draw(name: bytes) -> int:
            settings = self.settings
            return mix(settings.seed ^ int.from_bytes(name), settings.key, self._picks)

        self.rounds_since_probe_up = draw(b"BBR_RNDS") % 2
        self.bw_probe_wait_ns = 2 * NS_PER_SECOND + draw(b"BBR_WAIT") % NS_PER_SECOND
        self._picks += 1

    def _start_refill(self) -> None:
        """StartProbeBW_REFILL ()."""
        self._reset_short_term_model()
        self.bw_probe_up_rounds = self.bw_probe_up_acked = 0
        self.prev_probe_precautionary = False
        self.is_bw_probe_stopping = False
        self._start_round()
        self.state = "refill"

    def _start_up(self, rs: RateSample) -> None:
        """StartProbeBW_UP ()."""
        self._start_round()
        self._reset_full_bw(rs.delivery_rate)
        self.state = "up"
        self._raise_slope()

    def _raise_slope(self) -> None:
        """RaiseInflightLongtermSlope (): twice as many steps for each window of ACKs."""
        growth = 1 << self.bw_probe_up_rounds
        self.bw_probe_up_rounds = min(self.bw_probe_up_rounds + 1, 30)
        self.probe_up_acked_per_inc = max(self.cwnd // growth, self.smss)

    # The delivery rate (§4.1.2.3)

    def _update_rate_sample(self, rs: RateSample, p: SentPacket, now_ns: int) -> None:
        """UpdateRateSample (P) for a packet that is acknowledged for the first time."""
        size = p.size
        rs.newly_acked += size
        self.delivered += size
        self.delivered_ns = now_ns
        if not p.is_lost:
            self.inflight -= size

        # The sample comes from the packet that was sent last.
        if not rs.has_data or (p.send_ns, p.stop) > (self.first_send_ns, rs.last_acked):
            rs.has_data = True
            rs.prior_delivered = p.delivered
            rs.prior_lost = p.lost
            rs.tx_in_flight = p.tx_in_flight
            rs.app_limited = p.app_limited
            rs.send_elapsed_ns = p.send_ns - p.first_send_ns
            rs.ack_elapsed_ns = now_ns - p.delivered_ns
            rs.last_acked = p.stop
            self.first_send_ns = p.send_ns

    def _generate_rate_sample(self, rs: RateSample) -> None:
        """GenerateRateSample (): what was delivered since the packet left, over the time it took."""
        if self.app_limited and self.delivered > self.app_limited:
            self.app_limited = 0
        if not rs.has_data:
            return

        # Neither the ACKs nor the packets may look faster than the slower of the two.
        interval = max(rs.send_elapsed_ns, rs.ack_elapsed_ns)
        rs.delivered = self.delivered - rs.prior_delivered
        rs.lost = self.lost - rs.prior_lost

        # Less than the shortest round trip: the ACK answers an earlier transmission.
        if interval > 0 and interval >= self.connection_min_rtt_ns:
            rs.delivery_rate = rs.delivered * NS_PER_SECOND // interval

    # Losses (§5.5.10.2)

    def _mark_lost(self, victims: list[SentPacket], now_ns: int) -> None:
        """Take packets in flight for lost, in ascending order."""
        for p in victims:
            p.is_lost = True
        for p in victims:
            self._handle_lost_packet(p, now_ns)

    def _handle_lost_packet(self, p: SentPacket, now_ns: int) -> None:
        """HandleLostPacket (P). The rate sample of the ACK stays as it is."""
        self.lost += p.size
        self.inflight -= p.size

        # NoteLoss ().
        if not self.is_loss_in_round:
            self.loss_round_delivered = self.delivered
            self._save_cwnd()
        self.is_loss_in_round = True
        self.loss_events_in_round += 1

        # Only losses of a probe for bandwidth set the long-term limit, and only once for each probe.
        if not self.check_probe_loss:
            return
        lost = self.lost - p.lost
        if is_inflight_too_high(lost, p.tx_in_flight):
            volume = inflight_at_loss(p.tx_in_flight, lost, p.size)
            self._handle_inflight_too_high(volume, p.app_limited, now_ns)

    def _handle_inflight_too_high(self, volume: int, app_limited: bool, now_ns: int) -> None:
        """HandleInflightTooHigh (), with BBR.Beta = 0.7."""
        self.prev_probe_too_high = True
        self.check_probe_loss = False
        if not app_limited:
            self.inflight_longterm = max(volume, 7 * self.target_inflight // 10)
        if self.state == "up":
            self._start_down(now_ns)

    # The steps of UpdateModelAndState (§5.2.3)

    def _update_latest_delivery_signals(self, rs: RateSample) -> None:
        """UpdateLatestDeliverySignals () (§5.5.10.3)."""
        self.loss_round_start = False
        self.bw_latest = max(self.bw_latest, rs.delivery_rate)
        self.inflight_latest = max(self.inflight_latest, rs.delivered)
        if rs.has_data and rs.prior_delivered >= self.loss_round_delivered:
            self.loss_round_delivered = self.delivered
            self.loss_round_start = True

    def _update_congestion_signals(self, rs: RateSample) -> None:
        """UpdateCongestionSignals () (§5.5.10.3)."""
        self._update_max_bw(rs)
        if self.loss_round_start:
            self._adapt_lower_bounds()
            self.is_loss_in_round = False

    def _update_max_bw(self, rs: RateSample) -> None:
        """UpdateMaxBw () (§5.5.5), with UpdateRound () (§5.5.1)."""
        self.round_start = rs.has_data and rs.prior_delivered >= self.next_round_delivered
        if self.round_start:
            self._start_round()
            self.round_count += 1
            self.rounds_since_probe_up += 1

        # A flow with too little to send shows only that the path carries at least this much.
        rate = rs.delivery_rate
        if rate > 0 and (rate >= self.max_bw or not rs.app_limited):
            self._bw_filter[1] = max(self._bw_filter[1], rate)
            self.max_bw = max(self._bw_filter)

    def _adapt_lower_bounds(self) -> None:
        """AdaptLowerBoundsFromCongestion (): after a round trip with loss, slow down by up to 30%."""
        if self.state in ("startup", "refill", "up") or not self.is_loss_in_round:
            return
        bw = self.max_bw if self.bw_shortterm == INF else self.bw_shortterm
        volume = self.cwnd if self.inflight_shortterm == INF else self.inflight_shortterm
        self.bw_shortterm = max(self.bw_latest, 7 * bw // 10)
        self.inflight_shortterm = max(self.inflight_latest, 7 * volume // 10)

    def _update_ack_aggregation(self, rs: RateSample, now_ns: int) -> None:
        """UpdateACKAggregation () (§5.5.9)."""
        expected = self.bw * (now_ns - self.extra_acked_start_ns) // NS_PER_SECOND
        if self.extra_acked_delivered <= expected:
            # No more than expected has arrived: a new interval begins.
            self.extra_acked_delivered = expected = 0
            self.extra_acked_start_ns = now_ns
        self.extra_acked_delivered += rs.newly_acked
        extra = min(self.extra_acked_delivered - expected, self.cwnd)

        length = EXTRA_ACKED_ROUNDS if self.full_bw_reached else 1
        samples = window_max(self._extra_acked_filter, self.round_count, extra, length)
        self._extra_acked_filter = samples
        self.extra_acked = max(value for _, value in samples)

    def _check_full_bw_reached(self, rs: RateSample) -> None:
        """CheckFullBWReached () (§5.3.1.2): three round trips with less than 25% more bandwidth."""
        if self.full_bw_now or not self.round_start or rs.app_limited:
            return
        if 4 * rs.delivery_rate >= 5 * self.full_bw:
            self._reset_full_bw(rs.delivery_rate)
            return
        self.full_bw_count += 1
        self.full_bw_now = self.full_bw_count >= 3
        if self.full_bw_now:
            self.full_bw_reached = True

    def _check_startup_done(self, rs: RateSample) -> None:
        """CheckStartupDone (), with CheckStartupHighLoss () (§5.3.1.3)."""
        high_loss = (
            not self.full_bw_reached
            and self.loss_round_start
            and self.in_loss_recovery
            and self.loss_events_in_round >= STARTUP_FULL_LOSSES
            and is_inflight_too_high(rs.lost, rs.tx_in_flight)
        )
        if high_loss:
            self.full_bw_reached = True
            self.inflight_longterm = max(self.bdp, self.inflight_latest)

        if self.state == "startup" and self.full_bw_reached:
            # EnterDrain ().
            self.state = "drain"
            self.drain_start_round = self.round_count

    def _check_drain_done(self, now_ns: int) -> None:
        """CheckDrainDone () (§5.3.2)."""
        if self.state == "drain" and (
            self.inflight <= self._one_bdp(self.bw) or self.round_count > self.drain_start_round + 3
        ):
            self._start_down(now_ns)

    def _update_probe_bw_cycle_phase(self, rs: RateSample, found: int, now_ns: int) -> None:
        """UpdateProbeBWCyclePhase () (§5.3.3.9). `found` is C.inflight as the ACK found it."""
        if not rs.has_data or not self.full_bw_reached:
            return
        if self._adapt_long_term_model(rs):
            return

        if self.state in ("down", "cruise"):
            if self._is_time_to_probe_bw(now_ns):
                self._start_refill()
            elif self.state == "down" and self._is_time_to_cruise():
                self.state = "cruise"
        elif self.state == "refill":
            if self.round_start:
                self.check_probe_loss = True
                self._start_up(rs)
        elif self.state == "up" and self._is_time_to_go_down(rs, found):
            self.prev_probe_too_high = False
            self._start_down(now_ns)

    def _adapt_long_term_model(self, rs: RateSample) -> bool:
        """AdaptLongTermModel (). Return whether it has chosen the next state."""
        if self.is_bw_probe_stopping and self.round_start:
            # The last ACKs of the probe have arrived.
            self.check_probe_loss = False
            self.is_bw_probe_stopping = False
            if self.in_probe_bw:
                if not rs.app_limited:
                    # AdvanceMaxBwFilter () (§5.5.6). `max_bw` changes only with the next sample.
                    self._bw_filter = [self._bw_filter[1], 0]
                if self.prev_probe_precautionary and not self.prev_probe_too_high:
                    self._start_refill()
                    return True

        if is_inflight_too_high(rs.lost, rs.tx_in_flight) or self.inflight_longterm == INF:
            return False
        self.inflight_longterm = max(self.inflight_longterm, rs.tx_in_flight)
        if self.state == "up":
            self._probe_inflight_longterm_upward(rs)
        return False

    def _probe_inflight_longterm_upward(self, rs: RateSample) -> None:
        """ProbeInflightLongtermUpward (): raise the limit slowly at first, then faster."""
        if not self.is_cwnd_limited or self.cwnd < self.inflight_longterm:
            return
        acked = self.bw_probe_up_acked + rs.newly_acked
        steps, self.bw_probe_up_acked = divmod(acked, self.probe_up_acked_per_inc)
        self.inflight_longterm += steps * self.smss
        if self.round_start:
            self._raise_slope()

    def _is_time_to_probe_bw(self, now_ns: int) -> bool:
        """IsTimeToProbeBW () (§5.3.3.8.3).

        A Reno flow needs as many round trips as the BDP has packets to win back what a loss took. BBR
        does not probe more often than that, unless it is more than 63.
        """
        if now_ns > self.cycle_stamp_ns + self.bw_probe_wait_ns:
            return True
        reno_rounds = _divide_up(self.target_inflight, self.smss)
        return self.rounds_since_probe_up >= min(reno_rounds, MAX_PROBE_ROUNDS)

    def _is_time_to_cruise(self) -> bool:
        """IsTimeToCruise ()."""
        limit = min(self.inflight_with_headroom, self._one_bdp(self.max_bw))
        return self.inflight <= limit

    def _is_time_to_go_down(self, rs: RateSample, found: int) -> bool:
        """IsTimeToGoDown ()."""
        # After a probe with too much loss, the next one only touches the limit. It is reached if one
        # more segment would exceed it. (The draft compares after this ACK has made room.)
        if self.prev_probe_too_high and found + self.smss > self.inflight_longterm:
            self.prev_probe_precautionary = True
            return True
        if self.is_cwnd_limited and self.cwnd >= self.inflight_longterm:
            # The limit holds the bandwidth back, so a plateau says nothing.
            self._reset_full_bw(rs.delivery_rate)
            return False
        return self.full_bw_now

    def _update_min_rtt(self, rs: RateSample, now_ns: int) -> None:
        """UpdateMinRTT () (§5.3.4.3)."""
        self.min_rtt_expired = now_ns > self.min_rtt_stamp_ns + MIN_RTT_FILTER_NS
        if self.min_rtt_expired:
            self.probe_rtt_cwnd = self.bdp_multiple(self.bw, GAINS["probe_rtt"].cwnd)
        if rs.rtt_ns is not None and (rs.rtt_ns < self.min_rtt_ns or self.min_rtt_expired):
            self.min_rtt_ns = rs.rtt_ns
            self.min_rtt_stamp_ns = now_ns

    def _check_probe_rtt(self, rs: RateSample, now_ns: int) -> None:
        """CheckProbeRTT () (§5.3.4.3)."""
        if self.state != "probe_rtt" and self.min_rtt_expired and not self.idle_restart:
            self._save_cwnd()
            self.state = "probe_rtt"
            self.probe_rtt_done_ns = None
            self.is_bw_probe_stopping = True
            self._start_round()
        if self.state == "probe_rtt":
            self._handle_probe_rtt(now_ns)
        if rs.delivered > 0:
            self.idle_restart = False

    @property
    def _probe_rtt_limit(self) -> int:
        """ProbeRTTCwnd () (§5.6.4.5)."""
        half = self.bdp_multiple(self.bw, GAINS["probe_rtt"].cwnd)
        return max(min(half, self.probe_rtt_cwnd), self.min_pipe_cwnd)

    def _handle_probe_rtt(self, now_ns: int) -> None:
        """HandleProbeRTT (): stay for 200 ms and a round trip once little is in flight."""
        self._mark_app_limited()
        if self.probe_rtt_done_ns is None:
            if self.inflight <= self._probe_rtt_limit:
                self.probe_rtt_done_ns = now_ns + PROBE_RTT_NS
                self.probe_rtt_round_done = False
                self._start_round()
            return
        if self.round_start:
            self.probe_rtt_round_done = True
        if self.probe_rtt_round_done:
            self._check_probe_rtt_done(now_ns)

    def _check_probe_rtt_done(self, now_ns: int) -> None:
        """CheckProbeRTTDone () and ExitProbeRTT () (§5.3.4.4)."""
        if self.probe_rtt_done_ns is None or now_ns <= self.probe_rtt_done_ns:
            return
        self.min_rtt_stamp_ns = now_ns
        self._restore_cwnd()
        self._reset_short_term_model()
        if self.full_bw_reached:
            self._start_down(now_ns)
            self.state = "cruise"
        else:
            self.state = "startup"

    def _advance_latest_delivery_signals(self, rs: RateSample) -> None:
        """AdvanceLatestDeliverySignals () (§5.5.10.3)."""
        if self.loss_round_start:
            self.bw_latest = rs.delivery_rate
            self.inflight_latest = rs.delivered
            self.loss_events_in_round = 0

    def update_model_and_state(self, rs: RateSample, found: int, now_ns: int) -> None:
        """UpdateModelAndState () (§5.2.3)."""
        self._update_latest_delivery_signals(rs)
        self._update_congestion_signals(rs)
        self._update_ack_aggregation(rs, now_ns)
        self._check_full_bw_reached(rs)
        self._check_startup_done(rs)
        self._check_drain_done(now_ns)
        self._update_probe_bw_cycle_phase(rs, found, now_ns)
        self._update_min_rtt(rs, now_ns)
        self._check_probe_rtt(rs, now_ns)
        self._advance_latest_delivery_signals(rs)
        # BoundBWForModel ().
        self.bw = min(self.max_bw, self.bw_shortterm)

    # Rate, quantum and window (§5.6)

    def _init_pacing_rate(self, rtt_ns: int) -> None:
        """InitPacingRate () (§5.6.2): the initial window in one round trip, times the gain."""
        gain, volume = GAINS["startup"].pacing, self.settings.initial_cwnd
        self.pacing_rate = gain * volume * NS_PER_SECOND // (100 * rtt_ns)

    def _set_pacing_rate(self, gain: int) -> None:
        """SetPacingRateWithGain () (§5.6.2): 1% less than the gain says.

        Before the pipe was full once, the rate never goes down.
        """
        rate = max(1, gain * self.bw * 99 // 10_000)
        if self.full_bw_reached or rate > self.pacing_rate:
            self.pacing_rate = rate

    def _set_send_quantum(self) -> None:
        """SetSendQuantum () (§5.6.3): what goes out in 1 ms, from 2 segments to 64 KB."""
        volume = self.pacing_rate * MILLISECOND // NS_PER_SECOND
        self.send_quantum = max(min(volume, MAX_QUANTUM), 2 * self.smss)

    def _set_cwnd(self, rs: RateSample) -> None:
        """SetCwnd () (§5.6.4.6)."""
        # UpdateMaxInflight ().
        cap = self.bdp_multiple(self.bw, GAINS[self.state].cwnd) + self.extra_acked
        max_inflight = self.quantization_budget(cap)

        cwnd = self.cwnd
        if self.full_bw_reached:
            cwnd = min(cwnd + rs.newly_acked, max_inflight)
        elif cwnd < max_inflight or self.delivered < self.settings.initial_cwnd:
            cwnd += rs.newly_acked
        cwnd = max(cwnd, self.min_pipe_cwnd)
        if self.state == "probe_rtt":
            cwnd = min(cwnd, self._probe_rtt_limit)

        # BoundCwndForModel () (§5.6.4.7).
        limit = INF
        if self.state in ("down", "refill", "up"):
            limit = self.inflight_longterm
        elif self.state in ("cruise", "probe_rtt"):
            limit = self.inflight_with_headroom
        self.cwnd = min(cwnd, max(min(limit, self.inflight_shortterm), self.min_pipe_cwnd))

    def update_on_ack(self, rs: RateSample, found: int, now_ns: int) -> None:
        """UpdateOnACK () (§5.2.3)."""
        self._generate_rate_sample(rs)
        first_rtt = self.min_rtt_ns == INF
        self.update_model_and_state(rs, found, now_ns)

        # The first round trip replaces the 1 ms of the start (§5.6.2).
        if first_rtt and rs.rtt_ns is not None:
            self._init_pacing_rate(rs.rtt_ns)
        self._set_pacing_rate(GAINS[self.state].pacing)
        self._set_send_quantum()
        self._set_cwnd(rs)

    # Sending

    def _peek(self) -> tuple[Segment | None, tuple[int, int, int]]:
        """The segment to send next, without sending it, and SND.NXT, HighRxt and RescueRxt after it.

        TCP with SACK chooses it. A rescue segment may start within a packet; then its last packet goes.
        """
        before = self.nxt, self.high_rxt, self.rescue_rxt
        if self.mode == "recovery":
            segment = self._next_seg()
        elif self.mode == "after_timeout":
            segment = self._next_hole()
        else:
            segment = self._new_data()
        after = self.nxt, self.high_rxt, self.rescue_rxt
        self.nxt, self.high_rxt, self.rescue_rxt = before

        if segment is not None:
            stop = segment.start + segment.size
            start = (stop - 1) // self.smss * self.smss
            segment = Segment(start, stop - start, segment.again)
        return segment, after

    @property
    def _has_room(self) -> bool:
        """A whole segment fits into the window."""
        return self.inflight + self.smss <= self.cwnd

    @property
    def _due_ns(self) -> int:
        """The first nanosecond at which pacing lets a packet leave."""
        return _divide_up(self.next_send_ticks, TICKS)

    @property
    def departure_ns(self) -> int | None:
        """When the next packet leaves if no ACK comes before, or None if one has to."""
        return self._due_ns if self._has_room and self._peek()[0] is not None else None

    def _handle_restart_from_idle(self, now_ns: int) -> None:
        """HandleRestartFromIdle () (§5.4.1), before each packet."""
        if self.inflight or not self.app_limited:
            return
        self.idle_restart = True
        self.extra_acked_start_ns = now_ns
        if self.in_probe_bw:
            self._set_pacing_rate(100)
        elif self.state == "probe_rtt":
            self._check_probe_rtt_done(now_ns)

    def _pace(self, size: int, now_ns: int) -> None:
        """Set the time of the next departure (§5.6.2).

        A packet that waited for its time leaves the fraction of a nanosecond to the next one.
        """
        start = self.next_send_ticks if self._due_ns >= now_ns else now_ns * TICKS
        delay = _divide_up(size * NS_PER_SECOND * TICKS, self.pacing_rate)
        self.next_send_ticks = start + max(TICKS, delay)

    def _transmit_packet(self, segment: Segment, now_ns: int) -> None:
        """OnTransmit () (§5.2.2), then the pacer, then OnPacketSent () (§4.1.2.2)."""
        self._handle_restart_from_idle(now_ns)
        self._pace(segment.size, now_ns)

        if self.inflight == 0:
            self.first_send_ns = self.delivered_ns = now_ns

        # Bytes that are still in flight do not count twice.
        start, size, again = segment
        earlier = self.packets.get(start)
        if earlier is None or earlier.is_lost:
            self.inflight += size
        out_of_order = earlier is None and start < next(reversed(self.packets), 0)

        self.packets[start] = SentPacket(
            start,
            start + size,
            send_ns=now_ns,
            first_send_ns=self.first_send_ns,
            delivered_ns=self.delivered_ns,
            delivered=self.delivered,
            lost=self.lost,
            tx_in_flight=self.inflight,
            app_limited=self.app_limited > 0,
            again=again,
        )
        if out_of_order:
            # It had been reported, but the timeout has made the sender forget the reports.
            self.packets = dict(sorted(self.packets.items()))

    def _finish(self, now_ns: int, restart: bool) -> list[Segment]:
        """Send a segment if the window has room and its time has come. Then set the timer."""
        sent: list[Segment] = []
        if self._has_room and self._due_ns <= now_ns:
            segment, after = self._peek()
            if segment is not None:
                self._transmit_packet(segment, now_ns)
                self.nxt, self.high_rxt, self.rescue_rxt = after
                sent.append(segment)
        if not self._has_room:
            self.cwnd_limited = self.delivered + self.inflight
        self._set_timer(now_ns, restart, sent)
        return sent

    # What makes the sender act

    def begin(self, now_ns: int) -> list[Segment]:
        """The flow starts: OnInit () (§5.2.1)."""
        self.min_rtt_stamp_ns = self.extra_acked_start_ns = now_ns
        known = self.settings.initial_rtt
        self._init_pacing_rate(MILLISECOND if known is None else to_ns(known))
        self._set_send_quantum()
        return self._finish(now_ns, False)

    def on_tick(self, now_ns: int) -> list[Segment]:
        """Pacing lets the next packet leave. At any other time nothing happens."""
        if self.departure_ns != now_ns:
            self.timer_restarted = False
            return []
        return self._finish(now_ns, False)

    def on_ack(
        self, ack: int, blocks: list[Range], now_ns: int, rtt_ns: int, ece: bool = False
    ) -> list[Segment]:
        """Handle one ACK. The arguments are those of `SackSender.on_ack`.

        A mark changes nothing: the draft leaves the response to ECN open (§3.7).
        """
        self._check_app_limited()
        found = self.inflight
        mode_before = self.mode
        una = max(self.una, min(ack, self.nxt))
        advanced = self.una < una

        # The scoreboard (RFC 6675, Update).
        known = byte_count(beyond(una, self.sacked))
        self.sacked = update(una, self.nxt, self.sacked, blocks)
        reports_new = known < byte_count(self.sacked)
        self.una = una

        # The packets that are acknowledged for the first time.
        rs = RateSample()
        for p in self._arrived():
            self._update_rate_sample(rs, p, now_ns)
            del self.packets[p.start]
        if rs.has_data:
            rs.rtt_ns = rtt_ns
            self.connection_min_rtt_ns = min(self.connection_min_rtt_ns, rtt_ns)

        # The end of a recovery.
        if mode_before != "ordinary" and self.control.recovery_point <= una:
            self.control.in_recovery = False
            self._restore_cwnd()

        self._mark_lost(self._found_lost(), now_ns)

        # A recovery starts if this ACK reports new data, and the packet at SND.UNA is lost.
        if (
            mode_before != "recovery"
            and self.mode == "ordinary"
            and reports_new
            and is_lost(self.smss, self.sacked, una)
        ):
            self._enter_recovery()

        self.update_on_ack(rs, found, now_ns)
        return self._finish(now_ns, advanced)

    def _arrived(self) -> list[SentPacket]:
        """The packets that `una` or the scoreboard covers now."""
        top = self.sacked[-1][1] if self.sacked else self.una
        packets = []
        for p in self.packets.values():
            if p.stop > top:
                break
            if p.stop <= self.una or any(a <= p.start and p.stop <= b for a, b in self.sacked):
                packets.append(p)
        return packets

    def _found_lost(self) -> list[SentPacket]:
        """The packets in flight for which IsLost () of RFC 6675 holds now.

        A packet that was sent again is left out, because this rule cannot see its loss.
        """
        victims = []
        for p in self.packets.values() if self.sacked else ():
            if not is_lost(self.smss, self.sacked, p.start):
                # No later one is lost either.
                break
            if not p.is_lost and not p.again:
                victims.append(p)
        return victims

    def _enter_recovery(self) -> None:
        """OnEnterFastRecovery () (§5.6.4.4). The window does not change."""
        self._save_cwnd()
        first = self._unsacked(self.una) or (self.una, self.nxt)
        self.control.in_recovery, self.control.recovery_point = True, self.nxt
        self.high_rxt = self.una
        self.rescue_rxt = min(first[0] + self.smss, first[1])

    def on_timeout(self, now_ns: int) -> list[Segment]:
        """The retransmission timer expired: OnEnterRTO () (§5.6.4.4), and RFC 6675 §5.1."""
        # The expiry of an earlier timer.
        if self.timer_ns != now_ns:
            self.timer_restarted = False
            return []

        # Everything in flight is lost. The window has room for one segment.
        self._check_app_limited()
        self._mark_lost([p for p in self.packets.values() if not p.is_lost], now_ns)
        self._save_cwnd()
        self.cwnd = self.inflight + self.smss

        self.control.in_recovery, self.control.recovery_point = False, self.nxt
        self.sacked = []
        self.high_rxt = self.una
        self.rto_ns = min(MAX_RTO_NS, 2 * self.rto_ns)
        return self._finish(now_ns, True)
