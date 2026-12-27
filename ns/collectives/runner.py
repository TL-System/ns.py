"""Run a message schedule over the hosts and links of a Network."""

from collections.abc import Callable, Generator, Hashable, Sequence
from graphlib import TopologicalSorter

import networkx as nx
import simpy

from ns.collectives.message import Message
from ns.collectives.nvlink import FoldedRing, LocalTransfer, NVLink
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


def _validate(net: Network, hosts: Sequence[Hashable], messages: Sequence[Message]) -> None:
    """Check the ranks and their dependencies before scheduling any events."""
    if not hosts or any(h not in net.hosts for h in hosts):
        raise ValueError("Give network host labels in rank order.")

    for i, m in enumerate(messages):
        if not (0 <= m.src < len(hosts) and 0 <= m.dst < len(hosts)):
            raise ValueError(f"Message {i} needs a host for each rank.")
        if m.id != i or any(p not in range(len(messages)) for p in m.after):
            raise ValueError("Message IDs must index the schedule.")
        if any(m.src not in (messages[p].src, messages[p].dst) for p in m.after):
            raise ValueError(f"Message {i} waits for one its rank never sees.")

    # A cycle would leave the ranks waiting on each other forever.
    TopologicalSorter({m.id: m.after for m in messages}).prepare()


class Collective:
    """Run on host labels in rank order, with flow ID first_flow + message.id.

    As in Days, acked[i] waits for the last ACK and received[i] for in-order
    delivery. On NVLink these events mark the sender timer and the arrival.
    Yield done for all ACKs and local arrivals. Times and compute are in seconds.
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
        _validate(net, hosts, messages)
        self._messages = messages
        self._hosts = [net.hosts[h] for h in hosts]
        self._env = self._hosts[0].env
        self._tcp = tcp
        self._roce = roce

        self.started: dict[int, float] = {}  # Release time in seconds by message ID.

        # One turn per rank for opening TCP windows. Stays empty without TCP.
        self._tcp_turns: list[simpy.Resource] = []

        # A message with no predecessors can start as soon as its rank finishes compute.
        self._compute_done: dict[Host, ScheduledEvent] = {}
        start_ns = to_ns(self._env.now) + to_ns(compute)
        if compute:
            self._start_compute(start_ns)

        local = {}
        if nvlink is not None:
            local = nvlink.plan(net, hosts, messages)

        if isinstance(local, FoldedRing):
            # All sends and receipts at a rank share its one finish event.
            finish = local.schedule(self._hosts, start_ns, self._compute_done)
            self.acked = [finish[m.src] for m in messages]
            self.received = [finish[m.dst] for m in messages]
            self.done = self._env.all_of(finish)
            self._last_completion = seconds(start_ns + local.duration_ns)
        else:
            self._last_completion = seconds(start_ns)
            self._start_messages(net, hosts, first_flow, local)

    def _start_compute(self, end_ns: int) -> None:
        """Give each rank a compute timer, even if it has no messages."""
        env = self._env
        for host in self._hosts:
            # Defer the timer's packet ID until initial sends at this instant
            # have reserved theirs, including sends from other collectives.
            call_at(env, to_ns(env.now), Host.next_packet_id, host)
            self._compute_done[host] = ScheduledEvent(env, end_ns, TIMER, host.origin.draw())

    def _start_messages(
        self,
        net: Network,
        hosts: Sequence[Hashable],
        first_flow: int,
        local: dict[int, LocalTransfer],
    ) -> None:
        """Register local and routed messages in schedule order to break ties."""
        env = self._env
        self.received = [env.event() for _ in self._messages]
        self.acked = [env.event() for _ in self._messages]

        # A network ACK follows delivery. A local sender can finish earlier,
        # so wait for the receiving rank too. Empty schedules still compute.
        completions = self.acked.copy()
        for message_id in local:
            completions.append(self.received[message_id])
        if not self._messages:
            completions.extend(self._compute_done.values())
        self.done = env.all_of(completions)

        # Only routed messages need paths. Use the network's port order to
        # break ties between shortest paths, regardless of graph insertion order.
        routes = nx.Graph()
        if len(local) < len(self._messages):
            routes.add_edges_from(net.ports)

            # At each rank TCP opens one window at a time. Local timers
            # take their packet IDs in this same order in a mixed schedule.
            if self._roce is None:
                self._tcp_turns = [simpy.Resource(env) for _ in hosts]

        for m in self._messages:
            if m.id in local:
                env.process(self._local_message(m, local[m.id]))
                continue

            src = hosts[m.src]
            dst = hosts[m.dst]
            path = nx.shortest_path(routes, src, dst)
            fid = first_flow + m.id
            net.route(fid, path)
            flow = Flow(fid, src, dst, size=m.size, path=path)
            env.process(self._network_message(m, flow))

    def _ready(self, m: Message) -> simpy.Event | None:
        """Wait only for the completions the sending rank can observe."""
        if not m.after:
            return self._compute_done.get(self._hosts[m.src])

        waits = []
        for previous in m.after:
            if self._messages[previous].src == m.src:
                waits.append(self.acked[previous])
            else:
                waits.append(self.received[previous])
        return self._env.all_of(waits)

    def _local_message(self, m: Message, transfer: LocalTransfer) -> Generator[simpy.Event]:
        """Release a local send after its predecessors and any NVLS reduction."""
        src = self._hosts[m.src]
        ready = self._ready(m)
        if ready is not None:
            yield ready
        if transfer.reduction is not None:
            yield transfer.reduction.finished(src)

        self.started[m.id] = self._env.now
        if ready is not None and self._tcp_turns:
            yield from self._pass_turn(m.src)

        yield from transfer.deliver(src, self.acked[m.id])
        self._last_completion = self._env.now
        self.received[m.id].succeed(self._env.now)

    def _pass_turn(self, rank: int) -> Generator[simpy.Event]:
        """Queue behind the TCP senders of this rank that were released earlier.

        This takes no time. It only orders packet IDs: those senders reserve
        theirs before the local timer does, as in Days.
        """
        with self._tcp_turns[rank].request() as turn:
            yield turn

    def _network_message(self, m: Message, flow: Flow) -> Generator[simpy.Event]:
        """Release a routed message at the instant its last prerequisite completes."""
        env = self._env
        src = self._hosts[m.src]
        dst = self._hosts[m.dst]
        ready = self._ready(m)

        if self._roce is not None:
            # Reserve the card position and pacing ID in flow order.
            sender, sink = self._roce(flow, src, dst)
            if ready is not None:
                # A private priority holds only this pair, even with PFC.
                priority = sender.priority
                sender.priority = ready
                src.pause(ready)
                yield ready
                sender.priority = priority
                src.resume(ready)
            self.started[m.id] = env.now
        elif ready is not None:
            yield ready
            self.started[m.id] = env.now

            # Fill one opening window before the next sender reserves an ID.
            with self._tcp_turns[m.src].request() as turn:
                yield turn
                sender, sink = self._tcp(flow, src, dst)
                yield ScheduledEvent(env, to_ns(env.now), ARRIVAL, src.origin.draw())
        else:
            self.started[m.id] = env.now
            sender, sink = self._tcp(flow, src, dst)

        yield from self._watch(m, flow.fid, sender, sink)

    def _watch(
        self,
        m: Message,
        fid: int,
        sender: TCPPacketGenerator | RoCEPacketGenerator,
        sink: TCPSink | RoCESink,
    ) -> Generator[simpy.Event]:
        """Observe the last in-order byte and the final ACK at the two endpoints."""
        env = self._env
        received = self.received[m.id]
        acked = self.acked[m.id]

        def data(packet: Packet) -> None:
            sink.put(packet)
            if not received.triggered and sink.bytes_delivered == m.size:
                received.succeed(env.now)

        def feedback(packet: Packet) -> None:
            sender.put(packet)
            if not acked.triggered and packet.ack == m.size:
                self._last_completion = env.now
                acked.succeed(env.now)

        # Remove the taps once the host has seen the final ACK.
        src = self._hosts[m.src]
        dst = self._hosts[m.dst]
        dst.receivers[fid] = Tap(data)
        src.senders[fid] = Tap(feedback)
        yield acked
        src.senders[fid] = sender
        dst.receivers[fid] = sink

    @property
    def completion_time(self) -> float:
        """Absolute time in seconds, even if the simulation kept running."""
        if not self.done.triggered:
            raise RuntimeError("Collective unfinished. Run until its done event.")
        return self._last_completion
