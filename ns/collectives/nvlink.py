"""Time messages inside one server without sending packets through the network."""

from collections import Counter
from collections.abc import Callable, Generator, Hashable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

import simpy

from ns.collectives.message import Message, Schedule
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

if TYPE_CHECKING:
    from ns.collectives.runner import Collective


@dataclass
class _Reduction:
    """One NVLS timer shared by all recipients of a stripe."""

    duration_ns: int
    done: simpy.Event | None = None

    def start(self, head: Host) -> simpy.Event:
        """The first broadcast starts the timer after all contributions arrive."""
        if self.done is None:
            head.next_packet_id()
            end_ns = to_ns(head.env.now) + self.duration_ns
            self.done = ScheduledEvent(head.env, end_ns, TIMER, head.origin.draw())
        return self.done


@dataclass
class LocalTransfer:
    """A sender timer followed by a fixed trip from sender to receiver."""

    delay_ns: int  # Total time from release to receipt.
    lane_ns: int  # Time in flight, common to this directed pair of ranks.
    reduction: _Reduction | None = None  # Only for an NVLS broadcast.

    def notify(self, src: Host, acked: simpy.Event) -> Generator[simpy.Event]:
        """Wake the sender after its timer and return when the bytes arrive."""
        env = src.env

        # Days assigns a packet ID even to a timer. Skipping it would change
        # the IDs of later packets that this host sends over the network.
        src.next_packet_id()
        arrival_ns = to_ns(env.now) + self.delay_ns
        send_ns = arrival_ns - self.lane_ns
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

    def _delay(self, size: int, port_bytes: int) -> int:
        # The sender serializes its share of the traffic. The switch still
        # has one packet to forward. Round each byte-to-bit transmission up.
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

    def _transfers(self, local: list[Message], spec: Schedule) -> dict[int, LocalTransfer]:
        """Split each delay into a sender timer and a shared lane delay."""
        port_bytes = self._port_bytes(local, spec.all_to_all)
        delays = {}
        lanes = {}
        for m in local:
            delay_ns = self._delay(m.size, port_bytes[m.id])
            delays[m.id] = delay_ns

            # Days uses one lane per direction. Leave a positive timer even
            # for the shortest send (1 ns). Longer sends wait the rest at source.
            pair = (m.src, m.dst)
            lane_ns = delay_ns - 1
            if pair not in lanes or lane_ns < lanes[pair]:
                lanes[pair] = lane_ns

        reductions = {}
        if spec.reduction is not None:
            reductions = self._reductions(local, spec.reduction)

        # Only now do we know the shortest send on every lane.
        transfers = {}
        for m in local:
            transfer = LocalTransfer(delays[m.id], lanes[m.src, m.dst])
            if not m.reduce:
                transfer.reduction = reductions.get(m.channel)
            transfers[m.id] = transfer
        return transfers

    def plan(
        self,
        run: Collective,
        net: Network,
        hosts: Sequence[Hashable],
        messages: Sequence[Message],
        wait: Callable[[Message], simpy.Event | None],
        turns: list[simpy.Resource],
    ) -> dict[int, Generator[simpy.Event]] | None:
        """One timer process per local message, or one finish per rank for a ring."""
        server = [net.graph.nodes[h].get("server") for h in hosts]
        if None in server:
            raise ValueError("Each NVLink host needs a server attribute.")
        spec = messages if isinstance(messages, Schedule) else Schedule()
        env = net.hosts[hosts[0]].env
        ring = spec.ring
        if ring is not None and messages and len(set(server)) == 1:
            if not ring.bytes_per_channel:
                raise ValueError("A local ring needs a byte per rank per channel.")

            shared_bytes = ring.bytes_per_channel * ring.channels
            step_ns = self._delay(ring.bytes_per_channel, shared_bytes)
            start = to_ns(run._last_ack)
            end = start + ring.steps * step_ns
            run._last_ack = seconds(end)
            finish = [env.event() for _ in hosts]
            for label, event in zip(hosts, finish):
                h = net.hosts[label]
                call_at(env, start, Host.next_packet_id, h)
                call_at(env, end, event.succeed, run._last_ack, TIMER, h.origin.draw())
            run.acked = [finish[m.src] for m in messages]
            run.received = [finish[m.dst] for m in messages]
            run.done = env.all_of(finish)
            return None

        local = [m for m in messages if server[m.src] == server[m.dst]]
        if spec.reduction is not None and len(local) != len(messages):
            raise ValueError("NVLS needs all ranks on one server.")
        transfers = self._transfers(local, spec)

        def notify(m: Message) -> Generator[simpy.Event]:
            """Release the local send after its prerequisites and any reduction."""
            src = net.hosts[hosts[m.src]]
            transfer = transfers[m.id]
            ready = wait(m)
            if ready is not None:
                yield ready
            if transfer.reduction is not None:
                yield transfer.reduction.start(src)

            run.started[m.id] = env.now
            if turns and ready is not None and len(local) < len(messages):
                with turns[m.src].request() as turn:
                    yield turn

            yield from transfer.notify(src, run.acked[m.id])
            run._last_ack = env.now
            run.received[m.id].succeed(env.now)

        return {m.id: notify(m) for m in local}
