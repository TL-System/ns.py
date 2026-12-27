from collections import Counter
from collections.abc import Callable, Generator, Hashable, Sequence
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

    def _delay(self, size: int, shared: int) -> int:
        # Round up separately as each hop converts bytes to bits.
        tail = serialization_ns(min(size, self.mtu), self.rate)
        return 2 * self.delay_ns + serialization_ns(shared, self.rate) + tail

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
        sent, received = Counter(), Counter()
        if spec.all_to_all:
            for m in local:
                sent[m.src] += m.size if self.model == "load" else 1
                received[m.dst] += m.size
        delays, lanes, reduced = {}, {}, {}
        for m in local:
            port = (
                max(m.size, sent[m.src], received[m.dst])
                if self.model == "load"
                else m.size * sent.get(m.src, 1)
            )
            d = delays[m.id] = self._delay(m.size, port)
            lanes[m.src, m.dst] = min(lanes.get((m.src, m.dst), d - 1), d - 1)
        if spec.reduction is not None and len(local) != len(messages):
            raise ValueError("NVLS needs all ranks on one server.")
        stripes = Counter({m.channel: m.dst for m in spec if m.reduce}.values())

        def notify(m: Message) -> Generator[simpy.Event]:
            """The shortest send on each directed lane spends 1 ns at the sender."""
            src, stripe = net.hosts[hosts[m.src]], m.channel
            if (ready := wait(m)) is not None:
                yield ready
            if spec.reduction is not None and not m.reduce:
                if stripe not in reduced:
                    src.next_packet_id()
                    work = serialization_ns(stripes[m.src] * m.size, self.rate)
                    when = to_ns(env.now) + to_ns(spec.reduction) + work
                    reduced[stripe] = ScheduledEvent(env, when, TIMER, src.origin.draw())
                yield reduced[stripe]
            run.started[m.id] = env.now
            if turns and ready is not None and len(local) < len(messages):
                with turns[m.src].request() as turn:
                    yield turn
            src.next_packet_id()  # Days assigns an ID even to a notify timer.
            end = to_ns(env.now) + delays[m.id]
            yield ScheduledEvent(env, end - lanes[m.src, m.dst], TIMER, src.origin.draw())
            run.acked[m.id].succeed(env.now)
            yield ScheduledEvent(env, end, ARRIVAL, src.origin.draw())
            run._last_ack = env.now
            run.received[m.id].succeed(env.now)

        return {m.id: notify(m) for m in local}
