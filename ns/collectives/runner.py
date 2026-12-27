"""Run a message schedule over the hosts and links of a Network.

A schedule (see `message.py`) says who sends how much to whom, and what each
message waits for. `Collective` puts it to work: rank r runs on the r-th host
label it is given, and every message becomes its own flow, with its own sender
on one host and receiver ("sink") on the other. The flow takes a shortest path
and uses TCP, or RoCE (RDMA over Converged Ethernet, where the network card
does the transport). A message between two GPUs of one server can instead be
timed by NVLink (see `nvlink.py`).

One SimPy process per message waits until the message may start:

    predecessors complete --> released ("started") --> data flows
        --> last byte arrives ("received") --> last ACK returns ("acked")

A predecessor that the rank sent is complete once it is `acked`, and one that
the rank received once it is `received`. An ACK (acknowledgment) is the
receiver's note of how much it has.

For example, let host a send 100 bytes to host b through a switch, on links of
8 Gbit/s and 10 ns. b has them all at 220 ns, and a has the last ACK at 320 ns.
A message of b that waits for them can start at 220 ns, a message of a at
320 ns.

Events that fall into the same nanosecond are ordered by keys that hosts hand
out, and every packet takes a transmission ID from its host (see
`ns/utils/schedule.py`). Both are reserved in the order in which Days reserves
them, so several passages below care about who asks first.
"""

from collections.abc import Callable, Generator, Hashable, Sequence
from graphlib import TopologicalSorter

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
from ns.topos.routing import shortest_path
from ns.utils.recorder import Tap
from ns.utils.schedule import ARRIVAL, TIMER, ScheduledEvent, call_at, seconds, to_ns

# A factory for the two endpoints of a flow: it takes the flow, the sending host
# and the receiving host, and returns the sender and the sink.
type _Pair[S, R] = Callable[[Flow, Host, Host], tuple[S, R]]


def _tcp(flow: Flow, src: Host, dst: Host) -> tuple[TCPPacketGenerator, TCPSink]:
    """The default endpoints: TCP Reno with 1,000-byte segments, window of two."""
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

        # A rank only knows about the messages that it sends or receives.
        if any(m.src not in (messages[p].src, messages[p].dst) for p in m.after):
            raise ValueError(f"Message {i} waits for one its rank never sees.")

    # A cycle would leave the ranks waiting on each other forever.
    TopologicalSorter({m.id: m.after for m in messages}).prepare()


class Collective:
    """Run on host labels in rank order, with flow ID first_flow + message.id.

    As in Days, acked[i] waits for the last ACK and received[i] for in-order
    delivery. On NVLink these events mark the sender timer and the arrival.
    Yield done for all ACKs and local arrivals. Times and compute are in seconds.

    `acked[i]` and `received[i]` are SimPy events for message i, whose value is
    the time at which they fired. "In-order delivery" means that the receiver
    has every byte of the message. `started[i]` is the time at which the
    message was released: its predecessors are complete, though its first
    packet may still wait to be sent. A ring that runs entirely on one server
    releases no single messages, so `started` stays empty.

    Parameters
    ----------
    net: Network
        the network that carries the messages.
    messages: sequence of Message
        the schedule. Pass the original `Schedule` object, so that NVLink sees
        its settings.
    hosts: sequence
        the host labels of `net` in rank order.
    tcp: callable
        makes the TCP sender and sink of a flow. Defaults to TCP Reno with a
        1,000-byte segment size and an initial window of two segments.
    first_flow: int
        the flow ID of message 0. Defaults to 0. Collectives on one network
        need distinct ranges.
    compute: float
        the seconds that every rank computes before its first send. Defaults
        to 0.
    roce: callable or None
        makes the RoCE sender and sink of a flow. Defaults to None: use TCP.
    nvlink: NVLink or None
        times the messages inside a server. Defaults to None: every message
        goes through the network.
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

        # The schedule, the Host of each rank, and the endpoint factories.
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

        # Decide which messages NVLink times: none, some by message ID, or the
        # whole schedule as one ring.
        local = {}
        if nvlink is not None:
            local = nvlink.plan(net, hosts, messages)

        # `_last_completion` is the time in seconds of the latest completion so
        # far. Without any message it is the end of the compute.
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

        # Create every event first: a message may wait for a later one in the list.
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

        # At each rank TCP opens one window at a time. Local timers
        # take their packet IDs in this same order in a mixed schedule.
        if len(local) < len(self._messages) and self._roce is None:
            self._tcp_turns = [simpy.Resource(env) for _ in hosts]

        # The path of each pair of ranks, found when it is first needed.
        paths: dict[tuple[int, int], list[Hashable]] = {}

        # One process per message. A routed one also gets its flow and path now.
        for m in self._messages:
            if m.id in local:
                env.process(self._local_message(m, local[m.id]))
                continue

            src = hosts[m.src]
            dst = hosts[m.dst]
            pair = m.src, m.dst
            if pair not in paths:
                paths[pair] = shortest_path(net.graph, src, dst)
            path = paths[pair]
            fid = first_flow + m.id
            net.route(fid, path)
            flow = Flow(fid, src, dst, size=m.size, path=path)
            env.process(self._network_message(m, flow))

    def _ready(self, m: Message) -> simpy.Event | None:
        """Wait only for the completions the sending rank can observe.

        None means that there is nothing to wait for: the message starts now.
        """

        # A first send only waits for the compute of its rank, if there is one.
        if not m.after:
            return self._compute_done.get(self._hosts[m.src])

        # An earlier send of this rank is over with its last ACK. An incoming
        # message is over when its last byte has arrived.
        waits = []
        for previous in m.after:
            if self._messages[previous].src == m.src:
                waits.append(self.acked[previous])
            else:
                waits.append(self.received[previous])
        return self._env.all_of(waits)

    def _local_message(self, m: Message, transfer: LocalTransfer) -> Generator[simpy.Event]:
        """Release a local send after its predecessors and any NVLS reduction.

        An NVLink transfer is two timers: one until the sender is done
        (`acked`), a second until the bytes arrive (`received`).
        """
        src = self._hosts[m.src]
        ready = self._ready(m)
        if ready is not None:
            yield ready

        # An NVLS result cannot leave the head before it has been reduced.
        if transfer.reduction is not None:
            yield transfer.reduction.finished(src)

        # A message that waited queues behind the rank's TCP senders, if any.
        self.started[m.id] = self._env.now
        if ready is not None and self._tcp_turns:
            yield from self._pass_turn(m.src)

        # `deliver` fires `acked` on the way and returns at the arrival.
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
        """Release a routed message at the instant its last prerequisite completes.

        The two transports are set up at different times. A RoCE sender is
        created right away and held back until the release. A TCP sender is
        only created at the release.
        """
        env = self._env
        src = self._hosts[m.src]
        dst = self._hosts[m.dst]
        ready = self._ready(m)

        if self._roce is not None:
            # Reserve the card position and pacing ID in flow order.
            # (The network card serves its RoCE senders in turn, and the order
            # of creation gives each its place.)
            sender, sink = self._roce(flow, src, dst)
            if ready is not None:
                # A private priority holds only this pair, even with PFC.
                # PFC (priority flow control) pauses one priority, a class of
                # traffic. The event `ready` serves as a priority that nothing
                # else uses: the card sends nothing of this sender while it is
                # paused, and no PAUSE or RESUME from the network touches it.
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
            # Senders of one rank that are released together take turns, so
            # each window takes its packet IDs in one go. The event below
            # fires later in this same nanosecond, after the sender has sent.
            with self._tcp_turns[m.src].request() as turn:
                yield turn
                sender, sink = self._tcp(flow, src, dst)
                yield ScheduledEvent(env, to_ns(env.now), ARRIVAL, src.origin.draw())

        else:
            # Nothing to wait for: the message starts as the collective does.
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
        """Observe the last in-order byte and the final ACK at the two endpoints.

        A "tap" stands in the place of an endpoint on its host. It hands each
        packet to the real endpoint and then looks at what has changed.
        """
        env = self._env
        received = self.received[m.id]
        acked = self.acked[m.id]

        # At the receiver: has the sink now got every byte of the message?
        def data(packet: Packet) -> None:
            sink.put(packet)
            if not received.triggered and sink.bytes_delivered == m.size:
                received.succeed(env.now)

        # At the sender: does this reply acknowledge every byte?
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
        """Absolute time in seconds, even if the simulation kept running.

        It is the time of the last ACK or, if later, of the last arrival over
        NVLink. Without messages it is the end of the compute.
        """
        if not self.done.triggered:
            raise RuntimeError("Collective unfinished. Run until its done event.")
        return self._last_completion
