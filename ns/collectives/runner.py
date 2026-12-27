"""Run a message schedule over the hosts and links of a Network."""

from collections import Counter
from collections.abc import Callable, Generator, Hashable, Sequence
from graphlib import TopologicalSorter
from math import isfinite

import networkx as nx
import simpy

from ns.collectives.message import Message, Schedule
from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.topos.network import Network
from ns.utils.recorder import Tap
from ns.utils.schedule import (
    ARRIVAL, TIMER, ScheduledEvent, call_at, seconds, serialization_ns, to_ns,
)

type _Pair[S, R] = Callable[[Flow, Host, Host], tuple[S, R]]


def _tcp(flow: Flow, src: Host, dst: Host) -> tuple[TCPPacketGenerator, TCPSink]:
    cc = TCPReno(mss=1000, cwnd=2000)
    return TCPPacketGenerator(src.env, flow, cc, host=src), TCPSink(dst.env, host=dst)


class NVLink:
    """Days' NVSwitch delay omits SimAI's start latency and queueing.

    The port model assumes equal all-to-all messages. For unequal sizes
    the load model uses the busier end's byte count.
    """

    def __init__(self, graph: nx.Graph, rate: float, delay: float, *,
                 mtu: int = 1000, model: str = "port") -> None:
        if not isfinite(rate) or rate <= 0 or not rate.is_integer():
            raise ValueError("NVLink rate must be positive finite whole bits/s.")
        if not isfinite(delay) or to_ns(delay) <= 0:
            raise ValueError("NVLink delay must be positive and finite.")
        if model not in ("port", "load") or type(mtu) is not int or mtu <= 0:
            raise ValueError("Use model='port' or 'load' and a positive integer mtu.")
        self.servers = nx.get_node_attributes(graph, "server")
        self.rate, self.delay_ns = int(rate), to_ns(delay)
        self.mtu, self.model = mtu, model

    def _delay(self, size: int, shared: int) -> int:
        # Round up separately as each hop converts bytes to bits.
        tail = serialization_ns(min(size, self.mtu), self.rate)
        return 2 * self.delay_ns + serialization_ns(shared, self.rate) + tail

    def _delays(self, local: list[Message], all_to_all: bool) -> dict[int, tuple[int, int]]:
        """The shortest send on a directed lane spends 1 ns at the sender."""
        sent, received = Counter(), Counter()
        if all_to_all:
            for m in local:
                sent[m.src] += m.size if self.model == "load" else 1
                received[m.dst] += m.size
        delays, lanes = {}, {}
        for m in local:
            port = (max(m.size, sent[m.src], received[m.dst]) if self.model == "load"
                    else m.size * sent.get(m.src, 1))
            d = delays[m.id] = self._delay(m.size, port)
            pair = m.src, m.dst
            lanes[pair] = min(lanes.get(pair, d - 1), d - 1)
        return {m.id: (delays[m.id] - lanes[m.src, m.dst], delays[m.id]) for m in local}


class Collective:
    """Run on host labels in rank order, with flow ID first_flow + message.id.

    started[i] records release, acked[i] the last ACK or local send, and
    received[i] the last byte. Yield done for all three. Times are in seconds.
    """

    def __init__(
        self, net: Network, messages: Sequence[Message], hosts: Sequence[Hashable],
        tcp: _Pair[TCPPacketGenerator, TCPSink] = _tcp,
        *, first_flow: int = 0, compute: float = 0,
        roce: _Pair[RoCEPacketGenerator, RoCESink] | None = None,
        nvlink: NVLink | None = None,
    ) -> None:
        if not hosts or any(h not in net.hosts for h in hosts):
            raise ValueError("Give network host labels in rank order.")
        for i, m in enumerate(messages):
            if not (0 <= m.src < len(hosts) and 0 <= m.dst < len(hosts)):
                raise ValueError(f"Message {i} needs a host for each rank.")
            if m.id != i or any(p not in range(len(messages)) for p in m.after):
                raise ValueError("Message IDs must index the schedule.")
            if any(m.src not in (messages[p].src, messages[p].dst) for p in m.after):
                raise ValueError(f"Message {i} waits for one its rank never sees.")
        TopologicalSorter({m.id: m.after for m in messages}).prepare()
        nodes = [net.hosts[h] for h in hosts]
        env = nodes[0].env
        self.started: dict[int, float] = {}
        delays, reductions, stripes = {}, {}, Counter()
        fold = 0
        if nvlink:
            plan = messages if isinstance(messages, Schedule) else Schedule()
            if any(h not in nvlink.servers for h in hosts):
                raise ValueError("Each NVLink host needs a server attribute.")
            server = [nvlink.servers[h] for h in hosts]
            if plan.ring and plan and len(set(server)) == 1:
                steps, channels, size = plan.ring
                if not size:
                    raise ValueError("A local ring needs a byte per rank per channel.")
                fold = steps * nvlink._delay(size, size * channels)
            else:
                local = [m for m in messages if server[m.src] == server[m.dst]]
                delays = nvlink._delays(local, plan.all_to_all)
            if plan.reduce_ns is not None:
                if len(delays) != len(messages):
                    raise ValueError("NVLS needs all ranks on one server.")
                stripes.update({m.channel: m.dst for m in plan if m.reduce}.values())
        starts: dict[Host, simpy.Event] = {}
        start = to_ns(env.now) + to_ns(compute)
        self._end = seconds(start + fold)
        for host in nodes:
            if compute:
                call_at(env, to_ns(env.now), Host.next_packet_id, host)  # After roots.
                starts[host] = ScheduledEvent(env, start, TIMER, host.origin.draw())
            if fold:
                call_at(env, start, Host.next_packet_id, host)
                event = starts[host] = env.event()
                call_at(env, start + fold, event.succeed, self._end,
                        TIMER, host.origin.draw())
        if fold:
            self.acked = [starts[nodes[m.src]] for m in messages]
            self.received = [starts[nodes[m.dst]] for m in messages]
            self.done = env.all_of(starts.values())
            return
        self.received = [env.event() for _ in messages]
        self.acked = [env.event() for _ in messages]
        last = self.acked + [self.received[i] for i in delays]
        self.done = env.all_of(last or starts.values())
        routed = len(delays) < len(messages)
        turns = [simpy.Resource(env) for _ in hosts] if routed and roce is None else []

        def transfer(m: Message, flow: Flow | None) -> Generator[simpy.Event]:
            """Release a message at the instant its last prerequisite completes."""
            src, dst = nodes[m.src], nodes[m.dst]
            key = src.origin.draw
            waits = [self.acked[p] if messages[p].src == m.src else self.received[p]
                     for p in m.after]
            ready = env.all_of(waits) if waits else starts.get(src)
            received, acked = self.received[m.id], self.acked[m.id]
            if flow is not None and roce is not None:
                # Reserve the card position and pacing ID in flow order.
                sender, sink = roce(flow, src, dst)
                if ready is not None:
                    # A private priority holds only this pair, even with PFC.
                    priority, sender.priority = sender.priority, ready
                    src.pause(ready)
                    yield ready
                    sender.priority = priority
                    src.resume(ready)
            elif ready is not None:
                yield ready
            if nvlink and plan.reduce_ns is not None and not m.reduce:
                if m.channel not in reductions:
                    src.next_packet_id()
                    work = serialization_ns(stripes[m.src] * m.size, nvlink.rate)
                    when = to_ns(env.now) + plan.reduce_ns + work
                    reductions[m.channel] = ScheduledEvent(env, when, TIMER, key())
                yield reductions[m.channel]
            self.started[m.id] = env.now
            if turns and ready is not None:
                # Fill one opening window before the next sender reserves an ID.
                with turns[m.src].request() as turn:
                    yield turn
                    if flow is not None:
                        sender, sink = tcp(flow, src, dst)
                        yield ScheduledEvent(env, to_ns(env.now), ARRIVAL, key())
            elif roce is None and flow is not None:
                sender, sink = tcp(flow, src, dst)
            if flow is None:
                src.next_packet_id()  # Days assigns an ID even to a notify timer.
                lead, delay = delays[m.id]
                start = to_ns(env.now)
                yield ScheduledEvent(env, start + lead, TIMER, key())
                acked.succeed(env.now)
                yield ScheduledEvent(env, start + delay, ARRIVAL, key())
                self._end = env.now
                received.succeed(env.now)
                return

            def data(packet: Packet) -> None:
                sink.put(packet)
                if not received.triggered and sink.bytes_delivered == m.size:
                    received.succeed(env.now)

            def feedback(packet: Packet) -> None:
                sender.put(packet)
                if not acked.triggered and packet.ack == m.size:
                    self._end = env.now
                    acked.succeed(env.now)

            dst.receivers[flow.fid] = Tap(data)
            src.senders[flow.fid] = Tap(feedback)
            yield acked
            src.senders[flow.fid], dst.receivers[flow.fid] = sender, sink

        graph = nx.Graph(list(net.ports)) if routed else nx.Graph()
        for m in messages:
            fid, src, dst = first_flow + m.id, hosts[m.src], hosts[m.dst]
            if m.id in delays:
                env.process(transfer(m, None))
            else:
                path = nx.shortest_path(graph, src, dst)
                net.route(fid, path)
                env.process(transfer(m, Flow(fid, src, dst, size=m.size, path=path)))

    @property
    def completion_time(self) -> float:
        """Absolute time in seconds, even if the simulation kept running."""
        if not self.done.triggered:
            raise RuntimeError("Collective unfinished. Run until its done event.")
        return self._end
