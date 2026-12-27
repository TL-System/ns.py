"""A FIFO two-rate shaper with committed and peak token buckets.

A token is the right to send one byte. A bucket collects tokens at a steady rate
up to its size, which is the largest burst it allows. This shaper has two such
buckets:

* the committed bucket fills at the committed rate (CIR) and holds up to CBS
  bytes. It describes the traffic that is within the promised rate;
* the peak bucket fills at the peak rate (PIR) and holds up to PBS bytes. It is
  the hard limit on all traffic (a packet larger than the bucket is an
  exception, described in the class below).

Each packet gets a color that says how it fared: "green" fits the committed rate,
"yellow" goes beyond it, and "red" has to wait for the peak bucket. The peak
bucket is optional. Without it, the committed bucket is the only limit.

No process adds tokens one by one. The amounts depend only on the time that has
passed, so they are computed when the next packet is looked at, and a packet
that lacks tokens sleeps once, for exactly as long as they take to arrive. Times
are SimPy's float seconds and token amounts are float bytes. Neither is rounded,
to whole nanoseconds or to whole bytes.
"""

import math
from collections.abc import Callable, Generator
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.utils.retained_store import FORGOTTEN_FLAG, remove_packet


class TwoRateTokenBucketShaper:
    """Shape FIFO traffic at PIR and describe eligibility at service start.

    Both byte buckets begin full and refill continuously at their bit/s rates.
    With PIR configured, peak tokens alone gate departure: green fits both
    buckets, yellow fits only peak, and red requires a peak wait. Green takes
    tokens from both buckets. Only green uses committed tokens; yellow/red
    preserve that credit. The committed bucket therefore never delays a packet
    here; it only decides the color.

    Colors describe the head packet before its wait, rather than RFC 2698 arrival
    metering, which colors each packet as it arrives and delays none.

    With PIR absent, CIR gates departure: a packet that fits is green, and a
    packet that needs to wait is yellow. No packet is red.

    A packet larger than its gating bucket borrows the deficit by waiting at
    that rate, then leaves zero credit. This preserves large-packet compatibility
    but relaxes the burst envelope for that packet. For ordinary packet sizes,
    all traffic obeys PIR/PBS (or CIR/CBS with no PIR), and green traffic obeys
    CIR/CBS. "Obeys X/Y" means that over any stretch of t seconds, at most Y
    bytes plus X / 8 bytes per second leave. Idle refill is capped; waits refill
    the other bucket as well.

    The shaper has no buffer limit of its own, so it never drops a packet.

    Parameters
    ----------
    env: simpy.Environment
        The simulation environment.
    cir: float
        The positive Committed Information Rate (CIR) in bits/second.
    cbs: float
        The positive Committed Burst Size (CBS) in bytes.
    pir: float or None
        The positive Peak Information Rate (PIR) in bits/second, >= CIR.
        Defaults to None, which means no peak bucket.
    pbs: float or None
        The positive Peak Burst Size (PBS) in bytes, required with PIR and not
        allowed without it. Defaults to None.
    zero_buffer: bool
        Does this server have a zero-length buffer? This is useful when multiple
        basic elements need to be put together to construct a more complex element
        with a unified buffer. A packet then keeps its place in the buffer of the
        element before this one until it is released. Defaults to False.
    zero_downstream_buffer: bool
        Does this server's downstream element have a zero-length buffer? If so, packets
        may queue up in this element's own buffer rather than be forwarded to the
        next-hop element: a sent packet keeps its place here until the downstream
        element releases it. Defaults to False.
    debug: bool
        If True, prints more verbose debug information. Defaults to False.
    """

    def __init__(
        self,
        env: simpy.Environment,
        cir: float,
        cbs: float,
        pir: float | None = None,
        pbs: float | None = None,
        zero_buffer: bool = False,
        zero_downstream_buffer: bool = False,
        debug: bool = False,
    ) -> None:
        if (
            not math.isfinite(cir)
            or cir <= 0
            or not math.isfinite(cbs)
            or cbs <= 0
            or (pir is None) != (pbs is None)
            or pir is not None
            and pbs is not None
            and (not math.isfinite(pir) or pir < cir or not math.isfinite(pbs) or pbs <= 0)
        ):
            raise ValueError("Require finite CIR/CBS > 0 and optional PIR >= CIR, PBS > 0")

        # The packets held here. Normally these are the ones still waiting. With
        # a shared buffer downstream, sent packets also stay until released.
        self.store = simpy.Store(env)

        self.env = env

        # The next element, set by the caller.
        self.out: Any = None

        # The committed rate (bits/s) and burst size (bytes).
        self.cir = cir
        self.cbs = cbs

        # The peak rate (bits/s) and burst size (bytes), or None for both.
        self.pir = pir
        self.pbs = pbs

        self.packets_received = 0
        self.packets_sent = 0

        # For each packet that still holds a place in an earlier element's
        # buffer: how to release it, and where it is kept.
        self.upstream_updates = {}
        self.upstream_stores = {}

        self.zero_buffer = zero_buffer
        self.zero_downstream_buffer = zero_downstream_buffer

        # With a shared buffer downstream, `run` takes its work from a second
        # line, because `store` then also holds packets that are already sent.
        if self.zero_downstream_buffer:
            self.downstream_stores = simpy.Store(env)

        # Tokens in the two buckets in bytes, as of `update_time` in seconds.
        # Buckets start full when constructed. Without PIR, the peak amount is
        # None and stays unused.
        self.current_bucket_commit = cbs
        self.current_bucket_peak = pbs
        self.update_time = env.now

        self.debug = debug

        # 1 while a packet waits for tokens or is being handed over, else 0.
        self.busy = 0

        # The process that sends the packets, one after another.
        self.action = env.process(self.run())

    def update(self, packet: Packet) -> None:
        """Release upstream ownership after local or downstream completion.

        A downstream zero-buffer consumer calls this after removing the packet
        from our retained store; otherwise run() releases at local completion.
        Direct input without upstream ownership needs no callback.
        """

        if self.zero_buffer and packet in self.upstream_stores:
            # Shared ownership must follow downstream selection, not FIFO order.
            store = self.upstream_stores.pop(packet)
            callback = self.upstream_updates.pop(packet)

            # Take the packet out of the earlier element's buffer, then let that
            # element lower its counts.
            remove_packet(store, packet)
            callback(packet)

    def run(self) -> Generator[simpy.Event, Any]:
        """Wait for FIFO work and missing gating tokens; colors precede waits.

        The gating bucket is the one a packet may have to wait for: the peak
        bucket if there is one, else the committed bucket. This process handles
        one packet at a time, so a waiting packet holds back those behind it.
        """

        while True:
            # Sleep until there is a packet to send.
            if self.zero_downstream_buffer:
                packet = yield self.downstream_stores.get()
            else:
                packet = yield self.store.get()

            self.busy = 1
            now = self.env.now

            # Add, in one step, the tokens that have arrived since the last
            # count. Rates are bits/s; divide by 8 to refill byte-denominated
            # buckets. Whatever would overflow a bucket is lost.
            self.current_bucket_commit = min(
                self.cbs,
                self.current_bucket_commit + self.cir * (now - self.update_time) / 8.0,
            )
            if self.pir is not None:
                assert self.pbs is not None and self.current_bucket_peak is not None
                self.current_bucket_peak = min(
                    self.pbs,
                    self.current_bucket_peak + self.pir * (now - self.update_time) / 8.0,
                )
            self.update_time = now

            # Decide the color and take the tokens, waiting first if need be.
            #
            # Eligibility is assessed now; a wait preserves its initial color.
            # The gating bucket may borrow for a packet larger than capacity.
            if self.pir is not None:
                # Red: beyond the peak limit. Sleep until the missing peak
                # tokens have arrived (missing bytes * 8 bits, at PIR bits/s).
                if packet.size > self.current_bucket_peak:
                    yield self.env.timeout(
                        (packet.size - self.current_bucket_peak) * 8.0 / self.pir
                    )
                    # Peak refill was entirely consumed by this packet. The
                    # committed bucket still accrues tokens throughout the wait.
                    self.current_bucket_commit = min(
                        self.cbs,
                        self.current_bucket_commit
                        + self.cir * (self.env.now - self.update_time) / 8.0,
                    )
                    self.current_bucket_peak = 0.0
                    packet.color = "red"

                # Yellow: within the peak limit, but beyond the committed one.
                # The committed tokens are left for a later, smaller packet.
                elif packet.size > self.current_bucket_commit:
                    self.current_bucket_peak -= packet.size
                    packet.color = "yellow"

                # Green: within both limits, so it counts against both.
                else:
                    self.current_bucket_commit -= packet.size
                    self.current_bucket_peak -= packet.size
                    packet.color = "green"

            # With no peak bucket, CIR itself gates all departures.
            else:
                # Yellow: wait for the missing tokens, which leaves none.
                if packet.size > self.current_bucket_commit:
                    yield self.env.timeout(
                        (packet.size - self.current_bucket_commit) * 8.0 / self.cir
                    )
                    self.current_bucket_commit = 0.0
                    packet.color = "yellow"

                # Green: the tokens are already there.
                else:
                    self.current_bucket_commit -= packet.size
                    packet.color = "green"

            # Both buckets are now counted up to this instant.
            self.update_time = self.env.now

            # A synchronous downstream callback should observe finished service.
            self.busy = 0

            # Hand the packet over. A downstream element without a buffer also
            # gets the means to release the packet's place here later. Otherwise
            # the packet is done, and the earlier element can release it now.
            if self.zero_downstream_buffer:
                self.out.put(packet, upstream_update=self.update, upstream_store=self.store)
            else:
                self.update(packet)
                self.out.put(packet)

            self.packets_sent += 1
            if self.debug:
                print(
                    f"Sent out packet with id {packet.packet_id} "
                    f"belonging to flow {packet.flow_id} with color {packet.color}."
                )

    def put(
        self,
        packet: Packet,
        upstream_update: Callable[[Packet], None] | None = None,
        upstream_store: Any = None,
    ) -> simpy.Event:
        """Sends a packet to this element.

        An earlier element that shares its buffer passes `upstream_update` and
        `upstream_store` along: the call that releases the packet's place there,
        and the store that holds it. This needs `zero_buffer`. Without it, this
        element would never release that place, so it raises a `ValueError`.

        Returns an event of the internal store. A shaper accepts every packet.
        """

        # Note how to release the packet's place in the earlier element.
        if upstream_update is not None and upstream_store is not None:
            if not self.zero_buffer:
                raise ValueError(FORGOTTEN_FLAG)
            self.upstream_stores[packet] = upstream_store
            self.upstream_updates[packet] = upstream_update

        self.packets_received += 1

        # Join the line that `run` reads, if it is not `store` itself.
        if self.zero_downstream_buffer:
            self.downstream_stores.put(packet)

        return self.store.put(packet)
