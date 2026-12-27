"""Time messages inside one server without sending packets through the network.

The GPUs of a server are connected by their own fast links and switch (NVLink
and NVSwitch), apart from the network between servers. A message between two of
them therefore takes no network path. It is not cut into packets or queued:
its delay follows from a formula, and a timer stands for it.

    delay = 2 * hop delay + port bytes * 8 / rate + min(size, mtu) * 8 / rate

The first term is the propagation from GPU to switch and from switch to GPU.
The second is the time to put onto the sender's link all the bytes that share
it (serialization). The third is the switch forwarding the last packet. Sizes
are in bytes and rates in bits/s, hence the factor 8. Each serialization is
rounded up to whole nanoseconds. For 2,000 bytes alone on a port, at 32 Gbit/s
with 25 ns per hop and an MTU (largest packet) of 1,000 bytes:

    2 * 25 ns + 500 ns + 250 ns = 800 ns

The delay has two parts. First a timer at the sender, then the "time in flight"
to the receiver, which is the same for every send from one GPU to another (the
"lane" of that pair):

    release              acked                                received
       |---- sender timer ----|------- time in flight of lane ------|
       |<------------------------ delay --------------------------->|

The time in flight is the delay of the shortest send on the lane, minus 1 ns.
A longer send spends the extra time at the sender.

Two collectives are timed differently. NVLS adds a reduction timer at the head,
and a ring that runs entirely on one server is "folded" into one timer per rank.
"""

from collections import Counter
from collections.abc import Generator, Hashable, Sequence
from dataclasses import dataclass
from functools import partial

import simpy

from ns.collectives.message import Message, Ring, Schedule
from ns.host.host import Host
from ns.topos.network import Network
from ns.utils.schedule import (
    ARRIVAL,
    TIMER,
    ScheduledEvent,
    call_at,
    seconds,
    serialization_ns,
    to_ns,
)


def _take_packet_id(host: Host, _: simpy.Event) -> None:
    """Use up one packet ID of a host, as Days does for each timer it starts."""
    host.next_packet_id()


@dataclass
class FoldedRing:
    """On one server the whole ring takes the same time at every rank.

    The fold counts the same bytes for every rank in every step (it leaves out
    any remainder of the division), so all steps take equally long and one
    timer per rank can cover them all.
    """

    duration_ns: int

    def schedule(
        self,
        hosts: Sequence[Host],
        start_ns: int,
        compute_done: dict[Host, ScheduledEvent],
    ) -> list[simpy.Event]:
        """After compute, run one timer per rank for all the ring's steps.

        Returns the finish event of each rank, in rank order.
        """
        end_ns = start_ns + self.duration_ns
        end_time = seconds(end_ns)
        finish = []
        for host in hosts:
            # The single timer takes one packet ID when the rank's compute ends,
            # or right away without compute.
            env = host.env
            if host in compute_done:
                compute_done[host].callbacks.append(partial(_take_packet_id, host))
            else:
                call_at(env, start_ns, Host.next_packet_id, host)

            # The event's value is the finish time in seconds.
            event = env.event()
            call_at(env, end_ns, event.succeed, end_time, TIMER, host.origin.draw())
            finish.append(event)

        return finish


@dataclass
class _Reduction:
    """One NVLS timer shared by all recipients of a stripe.

    The head can send the sum of a stripe only after adding it up. Every
    broadcast of that stripe waits for this one timer.
    """

    duration_ns: int
    done: simpy.Event | None = None  # None until the timer is started.

    def finished(self, head: Host) -> simpy.Event:
        """Return the end of the reduction. The first broadcast to ask starts it.

        A broadcast asks once all contributions have reached the head, so the
        timer starts at that instant.
        """
        if self.done is None:
            # Like every timer, it takes one packet ID of its host.
            head.next_packet_id()
            end_ns = to_ns(head.env.now) + self.duration_ns
            self.done = ScheduledEvent(head.env, end_ns, TIMER, head.origin.draw())

        return self.done


@dataclass
class _Lane:
    """The way from one GPU to another, with the same time in flight for every send."""

    time_ns: int


@dataclass
class LocalTransfer:
    """A sender timer followed by a fixed trip from sender to receiver."""

    lane: _Lane  # Shared by all transfers from this sender to this receiver.
    delay_ns: int  # Total time from release to receipt.
    reduction: _Reduction | None = None  # Only for an NVLS broadcast.

    def deliver(self, src: Host, acked: simpy.Event) -> Generator[simpy.Event]:
        """Wake the sender after its timer and return when the bytes arrive."""
        env = src.env

        # Days assigns a packet ID even to a timer. Skipping it would change
        # the IDs of later packets that this host sends over the network.
        src.next_packet_id()

        # Count back from the arrival: the sender is done one time in flight
        # before it. The lane is read now, at the release.
        arrival_ns = to_ns(env.now) + self.delay_ns
        send_ns = arrival_ns - self.lane.time_ns
        yield ScheduledEvent(env, send_ns, TIMER, src.origin.draw())
        acked.succeed(env.now)

        # Reserve the arrival's place in the order only when the sender fires.
        # Arrivals precede timers at the same instant.
        yield ScheduledEvent(env, arrival_ns, ARRIVAL, src.origin.draw())


class NVLink:
    """Time a transfer between GPUs on the same server.

    Give the link rate in bits per second, the propagation delay of one hop
    in seconds and the MTU in bytes. The collective reads server membership
    from its network, so these settings can be reused on different fabrics.
    (The server of a host is its `server` attribute in the network's graph.)

    Days omits SimAI's start latency. Its default port model assumes equal
    message sizes in an all-to-all. Use the load model for uneven messages.

    Share one NVLink among all collectives of a run, and create them before the
    run starts. As in Days, they then agree on the time in flight between two GPUs.

    Parameters
    ----------
    rate: float
        the link rate in bits/s, a positive whole number.
    delay: float
        the propagation delay of one hop in seconds, at least one nanosecond
        after rounding.
    mtu: int
        the largest packet in bytes. Defaults to 1000.
    model: str
        how the sends of an all-to-all share a port. "port" (the default): a
        message shares it with as many messages of its own size as its rank
        sends on the server. "load": the larger of all bytes that leave the
        sender and all bytes that enter the receiver. In other collectives a
        message counts only its own bytes, and the model does not matter.
    """

    def __init__(self, rate: float, delay: float, *, mtu: int = 1000, model: str = "port") -> None:
        if not rate.is_integer() or rate <= 0:
            raise ValueError("NVLink rate must be positive finite whole bits/s.")

        if not 0 < delay < float("inf") or not to_ns(delay):
            raise ValueError("NVLink delay must be positive and finite.")

        if model not in ("port", "load") or type(mtu) is not int or mtu <= 0:
            raise ValueError("Use model='port' or 'load' and a positive integer mtu.")

        # The settings of the links.
        self.rate = int(rate)  # Bits per second.
        self.delay_ns = to_ns(delay)  # One hop, in whole nanoseconds.
        self.mtu = mtu  # Bytes.
        self.model = model

        # One lane for each directed pair of GPUs that some collective uses.
        self._lanes: dict[tuple[Host, Host], _Lane] = {}

    def plan(
        self,
        net: Network,
        hosts: Sequence[Hashable],
        messages: Sequence[Message],
    ) -> FoldedRing | dict[int, LocalTransfer]:
        """Plan one ring or give each local message its own transfer by ID.

        A message is local if both its ranks are on the same server. Messages
        that are not in the result go through the network.
        """

        # Look up server labels in rank order on the fabric used for this run.
        server = [net.graph.nodes[h].get("server") for h in hosts]
        if None in server:
            raise ValueError("Each NVLink host needs a server attribute.")

        # A hand-written list carries no collective-specific timing rules.
        spec = messages if isinstance(messages, Schedule) else Schedule()

        # A ring whose ranks all share one server is timed as a whole.
        if spec.ring is not None and messages and len(set(server)) == 1:
            return self._fold_ring(spec.ring)

        local = [m for m in messages if server[m.src] == server[m.dst]]
        if spec.reduction is not None and len(local) != len(messages):
            raise ValueError("NVLS needs all ranks on one server.")

        return self._transfers([net.hosts[h] for h in hosts], local, spec)

    def _fold_ring(self, ring: Ring) -> FoldedRing:
        """Time a whole ring: the number of steps times the delay of one step.

        For example, an AllReduce of 1,501 bytes on 3 GPUs takes 4 steps with 3
        channels of 1501 // 3 // 3 = 166 bytes. At 32 Gbit/s and 25 ns per hop,
        one step takes 50 + 125 (498 bytes on the port) + 42 (one packet of
        166 bytes) = 217 ns, and the ring 868 ns.
        """

        # Each step sends on every channel at once. Timing individual
        # messages would miss the sharing of one port across channels.
        if not ring.bytes_per_channel:
            raise ValueError(
                "This ring is too small for one server. Its size must be at least "
                "ranks * channels bytes, or ranks * ranks without channels=."
            )

        port_bytes = ring.channels * ring.bytes_per_channel
        step_ns = self._delay(ring.bytes_per_channel, port_bytes)
        return FoldedRing(ring.steps * step_ns)

    def _delay(self, size: int, port_bytes: int) -> int:
        """Return the delay in ns of a message of `size` bytes, see above."""

        # Once the sender serializes all the bytes sharing its port, the
        # switch still has one packet to forward. Convert bytes to bits and
        # round up to whole nanoseconds separately for the two hops.
        sender_ns = serialization_ns(port_bytes, self.rate)
        switch_ns = serialization_ns(min(size, self.mtu), self.rate)
        return 2 * self.delay_ns + sender_ns + switch_ns

    def _port_bytes(self, local: list[Message], all_to_all: bool) -> dict[int, int]:
        """How many bytes share the port with each local message, including its own."""
        if not all_to_all:
            return {m.id: m.size for m in local}

        # In an all-to-all the local sends start together. The port model
        # treats every send from this rank as if it had this message's size.
        if self.model == "port":
            sends = Counter(m.src for m in local)
            return {m.id: m.size * sends[m.src] for m in local}

        # For uneven traffic, the load model counts actual bytes and charges
        # the busier of the sender's output and the receiver's input.
        outgoing: Counter[int] = Counter()
        incoming: Counter[int] = Counter()
        for m in local:
            outgoing[m.src] += m.size
            incoming[m.dst] += m.size

        return {m.id: max(outgoing[m.src], incoming[m.dst]) for m in local}

    def _reductions(self, local: list[Message], reduction: float) -> dict[int, _Reduction]:
        """Each stripe needs one reduction at its head, regardless of fan-out.

        The result maps a stripe's channel number to its timer. The timer takes
        `reduction` seconds plus the time to put the result onto the head's
        port once. The port is shared with the results of all other stripes of
        the same head: with m stripes, one of b bytes counts as m * b bytes.
        """

        # All recipients get the same bytes from the same head. Keep one
        # copy per stripe so each counts just once against the head's port.
        broadcasts = {}
        for m in local:
            if not m.reduce:
                broadcasts[m.channel] = m

        # The number of stripes of each head, then one timer per stripe.
        stripes = Counter(m.src for m in broadcasts.values())
        reduce_ns = to_ns(reduction)
        reductions = {}
        for channel, m in broadcasts.items():
            port_bytes = stripes[m.src] * m.size
            send_ns = serialization_ns(port_bytes, self.rate)
            reductions[channel] = _Reduction(reduce_ns + send_ns)

        return reductions

    def _transfers(
        self,
        ranks: list[Host],
        local: list[Message],
        spec: Schedule,
    ) -> dict[int, LocalTransfer]:
        """Split each delay into a sender timer and the time in flight on a lane."""
        port_bytes = self._port_bytes(local, spec.all_to_all)

        # Only NVLS has reduction timers.
        reductions = {}
        if spec.reduction is not None:
            reductions = self._reductions(local, spec.reduction)

        transfers = {}
        for m in local:
            delay_ns = self._delay(m.size, port_bytes[m.id])

            # The shortest send sets the time in flight for every send on its
            # lane. Subtract 1 ns so even that send has a positive sender timer.
            # Longer sends spend the extra time at the sender.
            # A send reads its lane only at its release, so the collectives created
            # before the run starts all count.
            pair = ranks[m.src], ranks[m.dst]
            lane = self._lanes.setdefault(pair, _Lane(delay_ns - 1))
            lane.time_ns = min(lane.time_ns, delay_ns - 1)

            # A broadcast (not a reduce message) of a stripe waits for its timer.
            transfer = LocalTransfer(lane, delay_ns)
            if not m.reduce:
                transfer.reduction = reductions.get(m.channel)
            transfers[m.id] = transfer

        return transfers
