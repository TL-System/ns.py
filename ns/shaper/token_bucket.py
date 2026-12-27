"""A token bucket shaper: hold each packet back until it has earned enough tokens.

A shaper limits how fast traffic leaves, by delaying packets rather than dropping
them. A token bucket states the limit with two numbers. A token is the right to
send one byte. Tokens drip into a bucket at a steady rate, and each packet takes
as many tokens as it has bytes when it goes. A packet that finds too few waits
for the rest. Tokens that arrive while the bucket is full are lost.

The bucket size is therefore the largest burst: after a quiet spell, that many
bytes can leave at the same instant. In the long run, traffic cannot go faster
than the token rate. Over any stretch of t seconds, at most
bucket_size + rate * t / 8 bytes become eligible to leave. A packet larger than
the bucket is the exception to both limits (see the class below).

No process adds tokens one by one. The number in the bucket depends only on the
time that has passed, so the shaper computes it when a packet is next looked at.
When tokens are missing, it also knows exactly how long they take to arrive, and
schedules a single wait of that length.

Times are SimPy's float seconds and token amounts are float bytes. Neither is
rounded, to whole nanoseconds or to whole bytes.
"""

import math
from collections.abc import Callable, Generator
from typing import Any

import simpy

from ns.packet.packet import Packet
from ns.utils.retained_store import remove_packet


class TokenBucketShaper:
    """Shape FIFO packets with an initially full byte token bucket.

    FIFO means first in, first out. Only the packet at the head of the line waits
    for tokens, and everything behind it waits for that packet.

    Positive finite rates are bits/second and capacities are positive finite
    bytes. For packets no larger than the bucket, token eligibility times obey
    the rate/burst envelope: the limit of bucket_size plus rate / 8 bytes per
    second, over any stretch of time. A packet is eligible once its tokens are
    there. Without peak serialization these are departures.

    A peak rate is not a second bucket. It stands for the speed of the outgoing
    link: after its tokens are there, a packet still takes 8 * size / peak
    seconds to be put onto the link. With a peak rate, tokens gate these
    serialization starts: completed packets may bunch when a small packet follows
    a large one. A conservative completion window bound adds
    (rate / peak) * max_packet_bytes to the burst allowance. Tokens accrue
    during peak service too, and idle refill is capped.

    An oversized packet borrows its deficit by waiting at the average rate, then
    leaves zero credit. This compatibility policy lets large packets through but
    cannot enforce the ordinary burst envelope for that packet.

    The shaper has no buffer limit of its own, so it never drops a packet.

    Parameters
    ----------
    env: simpy.Environment
        The simulation environment.
    rate: float
        The positive token arrival rate in bits/second.
    bucket_size: float
        The token bucket size in bytes.
    peak: float or None
        The positive peak sending rate in bits/second. Defaults to None, an
        infinite peak sending rate with no service delay.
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
        rate: float,
        bucket_size: float,
        peak: float | None = None,
        zero_buffer: bool = False,
        zero_downstream_buffer: bool = False,
        debug: bool = False,
    ) -> None:
        if (
            not math.isfinite(rate)
            or rate <= 0
            or not math.isfinite(bucket_size)
            or bucket_size <= 0
            or peak is not None
            and (not math.isfinite(peak) or peak <= 0)
        ):
            raise ValueError("Require positive finite rate, bucket size and optional peak")

        # The packets held here. Normally these are the ones still waiting. With
        # a shared buffer downstream, sent packets also stay until released.
        self.store = simpy.Store(env)

        self.env = env

        # The token rate in bits/s, although tokens are counted in bytes.
        self.rate = rate

        # The next element, set by the caller.
        self.out: Any = None

        self.packets_received = 0
        self.packets_sent = 0

        # The most tokens the bucket holds, in bytes: the largest burst.
        self.bucket_size = bucket_size

        # The speed of the outgoing link in bits/s. None: sending takes no time.
        self.peak = peak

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

        # Tokens in the bucket in bytes, as of `update_time` in seconds. A bucket
        # starts full when constructed.
        self.current_bucket = bucket_size
        self.update_time = env.now

        self.debug = debug

        # 1 while a packet waits for tokens or is being sent, else 0.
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
            # Downstream may reorder packets. Release this exact object and clear
            # hooks first, so callbacks can safely reenter or repeat the release.
            store = self.upstream_stores.pop(packet)
            callback = self.upstream_updates.pop(packet)

            # Take the packet out of the earlier element's buffer, then let that
            # element lower its counts.
            remove_packet(store, packet)
            callback(packet)

        # `run` prints the same message, so with `debug` a released packet is
        # reported twice.
        if self.debug:
            print(f"Sent packet {packet.packet_id} from flow {packet.flow_id}.")

    def run(self) -> Generator[simpy.Event, Any]:
        """Wait for FIFO work, missing byte tokens, and optional peak service.

        This process handles one packet at a time. Sleeping for the head packet
        therefore holds back all the packets behind it, which keeps their order.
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
            # count. This covers idle time and the peak service of the previous
            # packet. Dividing bits/second by 8 gives byte tokens per second, and
            # whatever would overflow the bucket is lost.
            self.current_bucket = min(
                self.bucket_size,
                self.current_bucket + self.rate * (now - self.update_time) / 8.0,
            )
            self.update_time = now

            # Too few tokens: sleep exactly until the missing ones have arrived
            # (missing bytes * 8 bits, at `rate` bits/s). The packet uses all of
            # them, so the bucket is left empty. Otherwise it goes at once.
            #
            # Wait for the deficit even if size exceeds capacity: oversized
            # packets may borrow credit, but depart with an empty bucket.
            if packet.size > self.current_bucket:
                yield self.env.timeout((packet.size - self.current_bucket) * 8.0 / self.rate)
                self.current_bucket = 0.0
            else:
                self.current_bucket -= packet.size

            # The bucket is now counted up to this instant. Tokens that arrive
            # from here on are added when the next packet is looked at.
            self.update_time = self.env.now

            if self.peak is not None:
                # Serialize byte-sized packets on the optional bits/s peak link.
                yield self.env.timeout(packet.size * 8.0 / self.peak)

            # Clear this before `out.put`, so that the next element already sees
            # an idle shaper.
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
                print(f"Sent packet {packet.packet_id} from flow {packet.flow_id}.")

    def put(
        self,
        packet: Packet,
        upstream_update: Callable[[Packet], None] | None = None,
        upstream_store: Any = None,
    ) -> simpy.Event:
        """Sends a packet to this element.

        An earlier element that shares its buffer passes `upstream_update` and
        `upstream_store` along: the call that releases the packet's place there,
        and the store that holds it. They are remembered only with `zero_buffer`.
        Without it, this element never releases that place.

        Returns an event of the internal store. A shaper accepts every packet.
        """

        self.packets_received += 1

        # Note how to release the packet's place in the earlier element.
        if self.zero_buffer and upstream_update is not None and upstream_store is not None:
            self.upstream_stores[packet] = upstream_store
            self.upstream_updates[packet] = upstream_update

        # Join the line that `run` reads, if it is not `store` itself.
        if self.zero_downstream_buffer:
            self.downstream_stores.put(packet)

        return self.store.put(packet)
