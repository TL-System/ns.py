"""Run a message schedule over the hosts and links of a Network."""

from collections.abc import Callable, Generator, Hashable, Sequence
from graphlib import TopologicalSorter

import networkx as nx
import simpy

from ns.collectives.message import Message
from ns.collectives.nvlink import NVLink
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
from ns.utils.schedule import ARRIVAL, TIMER, ScheduledEvent, call_at, seconds, to_ns

type _Pair[S, R] = Callable[[Flow, Host, Host], tuple[S, R]]


def _tcp(flow: Flow, src: Host, dst: Host) -> tuple[TCPPacketGenerator, TCPSink]:
    cc = TCPReno(mss=1000, cwnd=2000)
    return TCPPacketGenerator(src.env, flow, cc, host=src), TCPSink(dst.env, host=dst)


class Collective:
    """Run on host labels in rank order, with flow ID first_flow + message.id.

    As in Days, acked[i] waits for the last ACK and received[i] for in-order
    delivery. Yield done for all ACKs. Times and compute are in seconds.
    """

    def __init__(
        self,
        net: Network,
        messages: Sequence[Message],
        hosts: Sequence[Hashable],
        tcp: _Pair[TCPPacketGenerator, TCPSink] = _tcp,
        *,
        first_flow: int = 0,
        compute: float = 0,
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
        env = net.hosts[hosts[0]].env
        self.started: dict[int, float] = {}
        self.received = [env.event() for _ in messages]
        self.acked = [env.event() for _ in messages]
        turns = [simpy.Resource(env) for _ in hosts] if roce is None else []
        starts = {}
        end_ns = to_ns(env.now) + to_ns(compute)
        if compute:
            for host in (net.hosts[h] for h in hosts):
                call_at(env, to_ns(env.now), Host.next_packet_id, host)  # After roots.
                starts[host] = ScheduledEvent(env, end_ns, TIMER, host.origin.draw())
        self._last_ack = seconds(end_ns)

        def wait(m: Message) -> simpy.Event | None:
            waits = [
                self.acked[p] if messages[p].src == m.src else self.received[p] for p in m.after
            ]
            return env.all_of(waits) if waits else starts.get(net.hosts[hosts[m.src]])

        local = nvlink.plan(self, net, hosts, messages, wait, turns) if nvlink else {}
        if local is None:  # One timer per rank replaces the entire ring.
            return
        last = self.acked + [self.received[i] for i in local]
        self.done = env.all_of(last or starts.values())

        def transfer(m: Message, flow: Flow) -> Generator[simpy.Event]:
            """Release a message at the instant its last prerequisite completes."""
            src, dst = net.hosts[flow.src], net.hosts[flow.dst]
            ready = wait(m)
            if roce is not None:
                # Reserve the card position and pacing ID in flow order.
                sender, sink = roce(flow, src, dst)
                if ready is not None:
                    # A private priority holds only this pair, even with PFC.
                    priority, sender.priority = sender.priority, ready
                    src.pause(ready)
                    yield ready
                    sender.priority = priority
                    src.resume(ready)
                self.started[m.id] = env.now
            elif ready is not None:
                yield ready
                self.started[m.id] = env.now
                # Fill one opening window before the next sender reserves an ID.
                with turns[m.src].request() as turn:
                    yield turn
                    sender, sink = tcp(flow, src, dst)
                    yield ScheduledEvent(env, to_ns(env.now), ARRIVAL, src.origin.draw())
            else:
                self.started[m.id] = env.now
                sender, sink = tcp(flow, src, dst)
            received, acked = self.received[m.id], self.acked[m.id]

            def data(packet: Packet) -> None:
                sink.put(packet)
                if not received.triggered and sink.bytes_delivered == m.size:
                    received.succeed(env.now)

            def feedback(packet: Packet) -> None:
                sender.put(packet)
                if not acked.triggered and packet.ack == m.size:
                    self._last_ack = env.now
                    acked.succeed(env.now)

            dst.receivers[flow.fid] = Tap(data)
            src.senders[flow.fid] = Tap(feedback)
            yield acked
            src.senders[flow.fid], dst.receivers[flow.fid] = sender, sink

        graph = nx.Graph(list(net.ports) if len(local) < len(messages) else None)
        for m in messages:
            if m.id in local:
                env.process(local[m.id])
                continue
            src, dst = hosts[m.src], hosts[m.dst]
            path = nx.shortest_path(graph, src, dst)
            fid = first_flow + m.id
            net.route(fid, path)
            env.process(transfer(m, Flow(fid, src, dst, size=m.size, path=path)))

    @property
    def completion_time(self) -> float:
        """Absolute time in seconds, even if the simulation kept running."""
        if not self.done.triggered:
            raise RuntimeError("Collective unfinished. Run until its done event.")
        return self._last_ack
