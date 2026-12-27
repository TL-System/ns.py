"""Time messages inside one server without sending packets through the network."""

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
    """On one server the whole ring takes the same time at every rank."""

    duration_ns: int

    def schedule(
        self,
        hosts: Sequence[Host],
        start_ns: int,
        compute_done: dict[Host, ScheduledEvent],
    ) -> list[simpy.Event]:
        """After compute, run one timer per rank for all the ring's steps."""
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

            event = env.event()
            call_at(env, end_ns, event.succeed, end_time, TIMER, host.origin.draw())
            finish.append(event)
        return finish


@dataclass
class _Reduction:
    """One NVLS timer shared by all recipients of a stripe."""

    duration_ns: int
    done: simpy.Event | None = None

    def finished(self, head: Host) -> simpy.Event:
        """Return the end of the reduction. The first broadcast to ask starts it."""
        if self.done is None:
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

    Days omits SimAI's start latency. Its default port model assumes equal
    message sizes in an all-to-all. Use the load model for uneven messages.

    Share one NVLink among all collectives of a run, and create them before the
    run starts. As in Days, they then agree on the time in flight between two GPUs.
    """

    def __init__(self, rate: float, delay: float, *, mtu: int = 1000, model: str = "port") -> None:
        if not rate.is_integer() or rate <= 0:
            raise ValueError("NVLink rate must be positive finite whole bits/s.")

        if not 0 < delay < float("inf") or not to_ns(delay):
            raise ValueError("NVLink delay must be positive and finite.")

        if model not in ("port", "load") or type(mtu) is not int or mtu <= 0:
            raise ValueError("Use model='port' or 'load' and a positive integer mtu.")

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
        """Plan one ring or give each local message its own transfer by ID."""
        # Look up server labels in rank order on the fabric used for this run.
        server = [net.graph.nodes[h].get("server") for h in hosts]
        if None in server:
            raise ValueError("Each NVLink host needs a server attribute.")

        # A hand-written list carries no collective-specific timing rules.
        spec = messages if isinstance(messages, Schedule) else Schedule()
        if spec.ring is not None and messages and len(set(server)) == 1:
            return self._fold_ring(spec.ring)

        local = [m for m in messages if server[m.src] == server[m.dst]]
        if spec.reduction is not None and len(local) != len(messages):
            raise ValueError("NVLS needs all ranks on one server.")

        return self._transfers([net.hosts[h] for h in hosts], local, spec)

    def _fold_ring(self, ring: Ring) -> FoldedRing:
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
        """Each stripe needs one reduction at its head, regardless of fan-out."""
        # All recipients get the same bytes from the same head. Keep one
        # copy per stripe so each counts just once against the head's port.
        broadcasts = {}
        for m in local:
            if not m.reduce:
                broadcasts[m.channel] = m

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
        reductions = {}
        if spec.reduction is not None:
            reductions = self._reductions(local, spec.reduction)

        transfers = {}
        for m in local:
            delay_ns = self._delay(m.size, port_bytes[m.id])

            # The shortest send sets the time in flight for every send on its
            # lane. Subtract 1 ns so even that send has a positive sender timer.
            # Longer sends spend the extra time at the sender.
            pair = ranks[m.src], ranks[m.dst]
            lane = self._lanes.setdefault(pair, _Lane(delay_ns - 1))
            lane.time_ns = min(lane.time_ns, delay_ns - 1)

            transfer = LocalTransfer(lane, delay_ns)
            if not m.reduce:
                transfer.reduction = reductions.get(m.channel)
            transfers[m.id] = transfer
        return transfers
