"""Let the receiver of a collective say when data may come (clear-to-send).

A receiver needs a free buffer before a message may arrive. NCCL, the collective library of NVIDIA,
has a few buffers ("slots") for each connection. For each free one the receiver sends a small
message, the clear-to-send (CTS), and the sender waits for it. So a receiver that is late or slow
holds the sender back, and every message costs an extra trip. Meta describes the effect in
"RDMA over Ethernet for Distributed AI Training at Meta Scale" (SIGCOMM 2024), section 5.2.2.

A connection is one channel from one rank to another. Its messages are cut into chunks of one slot,
numbered over the whole connection. With k slots:

    CTS of chunk i:  the receiver has entered the collective and consumed the chunks before i+1-k
    chunk i:         its data is there, the CTS of chunk i has arrived, the chunks before it have
                     started, and the chunks before i+1-k are acknowledged

The rules follow NCCL v2.32.7-1: `recvProxyProgress` and `sendProxyProgress` in src/transport/net.cc,
and `ncclIbIrecv` and `ncclIbIsend` in src/transport/net_ib/p2p.cc.

`Plan` turns a schedule into one in which each chunk and each CTS is a message of its own, with the
messages that it waits for. `RendezvousCollective` runs it. A message of 3,000 bytes with two
slots of 1,000 bytes becomes

    CTS 0, CTS 1 --> chunk 0, chunk 1
    chunk 0 received --> CTS 2;   CTS 2 received and chunk 0 acknowledged --> chunk 2
"""

from collections.abc import Callable, Generator, Hashable, Sequence
from dataclasses import dataclass, replace
from itertools import accumulate
from typing import Any, NamedTuple

import simpy

from ns.collectives.message import Message, Schedule
from ns.collectives.nvlink import LocalTransfer, NVLink
from ns.collectives.runner import Collective, _Pair, _tcp
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.topos.network import Network
from ns.utils.schedule import TIMER, ScheduledEvent, seconds, to_ns

# NCCL_NET_MAX_REQUESTS in src/include/plugin/nccl_net.h: the most slots of a connection.
MAX_SLOTS = 32


@dataclass(frozen=True, slots=True)
class Rendezvous:
    """The buffers of a connection and the clear-to-send messages.

    The defaults are those of the ring all-reduce, all-gather and reduce-scatter of NCCL. For a ring
    broadcast or a tree use 8 slots of 524,288 bytes.

    Parameters
    ----------
    slots: int
        buffers of a connection at each of its two ends, 1 to 32. Defaults to 4.
    chunk_bytes: int
        bytes of a buffer, so also of a full chunk. Defaults to 1,048,576.
    cts_bytes: int
        bytes of a clear-to-send. Defaults to 64, the size of the entry that NCCL writes.
    cts_priority: int or None
        the priority of the clear-to-send, 0 to 7, with RoCE and PFC. Defaults to None, that of the
        data.
    consume_ns: int
        nanoseconds in which the receiver empties one buffer. It empties them one after the other.
        Defaults to 0.
    """

    slots: int = 4
    chunk_bytes: int = 1 << 20
    cts_bytes: int = 64
    cts_priority: int | None = None
    consume_ns: int = 0

    def __post_init__(self) -> None:
        if not 1 <= self.slots <= MAX_SLOTS:
            raise ValueError(f"slots must be between 1 and {MAX_SLOTS}.")
        if self.chunk_bytes < 1 or self.cts_bytes < 1:
            raise ValueError("chunk_bytes and cts_bytes must be positive.")
        if self.cts_priority is not None and not 0 <= self.cts_priority <= 7:
            raise ValueError("cts_priority must be between 0 and 7.")
        if self.consume_ns < 0:
            raise ValueError("consume_ns must be nonnegative.")

    def chunks(self, size: int) -> list[int]:
        """Cut a message of `size` bytes into full chunks and the rest."""
        return [min(self.chunk_bytes, size - at) for at in range(0, size, self.chunk_bytes)]


class Needs(NamedTuple):
    """What a chunk, a CTS or a copy waits for, as numbers of chunks of its connection.

    `messages` are numbers of messages of the connection: the data of each has to be there.
    """

    enter: bool = False
    messages: tuple[int, ...] = ()
    granted: tuple[int, ...] = ()  # A CTS that arrived at the sender.
    acked: tuple[int, ...] = ()
    delivered: tuple[int, ...] = ()
    copied: tuple[int, ...] = ()


class Connection:
    """The messages of one channel from one rank to another, cut into chunks.

    `sizes` are the bytes of the messages, in the order in which they are sent.
    """

    def __init__(self, config: Rendezvous, sizes: Sequence[int]) -> None:
        self.config = config

        # For each chunk its message, its offset in it and its size.
        self.chunks = [
            (number, i * config.chunk_bytes, size)
            for number, total in enumerate(sizes)
            for i, size in enumerate(config.chunks(total))
        ]

        # The number of the first chunk after each message.
        self.ends = list(accumulate(len(config.chunks(size)) for size in sizes))

    def _last(self, count: int, end: int) -> tuple[int, ...]:
        """The last `count` chunks before chunk `end`.

        They stand for all chunks before it. No chunk starts before the one `slots` places earlier
        is done, so an earlier one cannot be the last to finish.
        """
        return tuple(range(max(0, end - count), max(0, end)))

    def _consumed(self, end: int) -> Needs:
        """The chunks before chunk `end` have left their slots."""
        if self.config.consume_ns:
            return Needs(copied=self._last(1, end))
        return Needs(delivered=self._last(self.config.slots, end))

    def cts(self, i: int) -> Needs:
        """The first ones wait for the receiver to enter, each later one for a slot."""
        slots = self.config.slots
        return self._consumed(i + 1 - slots)._replace(enter=i < slots)

    def data(self, i: int) -> Needs:
        """Chunks start in order, so chunk i also waits for what the ones before it wait for."""
        slots = self.config.slots
        recent = self._last(slots, i + 1)
        return Needs(
            messages=tuple(dict.fromkeys(self.chunks[j][0] for j in recent)),
            granted=recent,
            acked=self._last(slots, i + 1 - slots),
        )

    def copy(self, i: int) -> Needs:
        """The receiver empties one slot at a time, in order."""
        return Needs(delivered=(i,), copied=self._last(1, i))

    def delivery(self, message: int) -> Needs:
        """What a rank waits for that needs the bytes of this message."""
        return self._consumed(self.ends[message])

    def completion(self, message: int) -> Needs:
        """What the sender waits for before a step that follows this message."""
        return Needs(acked=self._last(self.config.slots, self.ends[message]))


class Task(NamedTuple):
    """What a message of the expanded schedule is.

    The fields are in the order in which tasks go that start on one host at the same nanosecond:
    first messages inside a server, then CTS messages, then data. Within the last two, one chunk of
    every connection in turn. A copy sends nothing and comes last.
    """

    kind: int
    chunk: int
    connection: int


LOCAL, CTS, DATA, COPY = range(4)


class Waits(NamedTuple):
    """Messages of the expanded schedule, and copies, that have to be over first."""

    messages: tuple[int, ...] = ()
    copies: tuple[Task, ...] = ()

    def joined(self, other: Waits) -> Waits:
        """Both lists together, each entry once."""
        messages = dict.fromkeys(self.messages + other.messages)
        return Waits(tuple(messages), tuple(dict.fromkeys(self.copies + other.copies)))


class Plan:
    """A schedule in which every message that crosses the network has chunks and CTS messages.

    `messages[i]` is the chunk, CTS or local message that `tasks[i]` says. It waits for the messages
    in its `after`. It also waits until the chunks in `copies[i]` have left their buffers, and if
    `enters[i]`, until its rank enters the collective. A copy is named by its task.

    `delivery(m)` and `completion(m)` say what stands for message m of the original schedule.

    The numbers are those of the flows in Days: messages inside a server in the order of the schedule,
    then every CTS, every chunk and, if `consume_ns` is not 0, every copy. Each of these three goes by
    chunk and then by connection. `count` is how many numbers that makes, copies included.

    Parameters
    ----------
    messages: sequence of Message
        the original schedule.
    config: Rendezvous
        the buffers.
    crosses: callable
        says whether a message from one rank to another uses the network. The others stay as they
        are, because no CTS is needed inside a server. Defaults to all.
    """

    def __init__(
        self,
        messages: Sequence[Message],
        config: Rendezvous,
        crosses: Callable[[int, int], bool] = lambda src, dst: True,
    ) -> None:
        self._original = messages
        self.original_count = len(messages)
        self.config = config

        # The connections in the order of their first message, and the messages of each in order.
        members: dict[tuple[int, int, int], list[Message]] = {}
        local = []
        for m in messages:
            if crosses(m.src, m.dst):
                members.setdefault((m.channel, m.src, m.dst), []).append(m)
            else:
                local.append(m)
        if not members:
            raise ValueError("Clear-to-send needs a message that crosses the network.")
        self._groups = list(members.values())
        self.connections = [Connection(config, [m.size for m in g]) for g in self._groups]

        # Where each routed message is: its connection and its place there.
        self._place = {m.id: (c, i) for c, g in enumerate(self._groups) for i, m in enumerate(g)}

        # Number the messages by their order in ties. Messages inside a server come first.
        routed = sorted(
            Task(kind, i, c)
            for c, connection in enumerate(self.connections)
            for i in range(len(connection.chunks))
            for kind in (CTS, DATA)
        )
        self.tasks = [Task(LOCAL, i, 0) for i in range(len(local))] + routed
        self.number = {task: i for i, task in enumerate(self.tasks)}
        self._local_number = {m.id: i for i, m in enumerate(local)}
        copies = len(routed) // 2 if config.consume_ns else 0
        self.count = len(self.tasks) + copies

        # Keep the settings that NVLink reads from the schedule.
        self.messages = Schedule()
        if isinstance(messages, Schedule):
            self.messages.all_to_all = messages.all_to_all
            self.messages.reduction = messages.reduction
        self.enters: list[bool] = []
        self.copies: list[tuple[Task, ...]] = []

        for m in local:
            self._add(m, not m.after, self._predecessors(m))
        for task in routed:
            self._add_routed(task)

    def _add_routed(self, task: Task) -> None:
        """Append one CTS or chunk."""
        _, i, c = task
        connection, group = self.connections[c], self._groups[c]
        if task.kind == CTS:
            # From the receiver to the sender.
            needs = connection.cts(i)
            channel, src, dst = group[0].channel, group[0].src, group[0].dst
            message = Message(0, dst, src, self.config.cts_bytes, (), channel=channel)
            enter = needs.enter
        else:
            needs = connection.data(i)
            index, offset, size = connection.chunks[i]
            whole = group[index]
            message = replace(whole, offset=whole.offset + offset, size=size)
            enter = any(not group[k].after for k in needs.messages)

        # A chunk also waits for what its collective says of its message, and of the ones before it.
        waits = self._translate(c, needs)
        for k in needs.messages:
            waits = waits.joined(self._predecessors(group[k]))
        self._add(message, enter, waits)

    def _add(self, m: Message, enter: bool, waits: Waits) -> None:
        self.messages.append(replace(m, id=len(self.messages), after=waits.messages))
        self.enters.append(enter)
        self.copies.append(waits.copies)

    def _translate(self, c: int, needs: Needs) -> Waits:
        """Turn numbers of chunks of connection `c` into numbers of messages."""
        after = [self.number[Task(CTS, i, c)] for i in needs.granted]
        after += [self.number[Task(DATA, i, c)] for i in needs.acked + needs.delivered]
        return Waits(tuple(after), tuple(Task(COPY, i, c) for i in needs.copied))

    def _predecessors(self, m: Message) -> Waits:
        """What message `m` waits for by the rules of its collective."""
        waits = Waits()
        for p in m.after:
            sent = self._original[p].src == m.src
            waits = waits.joined(self.completion(p) if sent else self.delivery(p))
        return waits

    def delivery(self, m: int) -> Waits:
        """What a step at the receiver waits for that needs message `m`."""
        if m in self._local_number:
            return Waits((self._local_number[m],))
        c, i = self._place[m]
        return self._translate(c, self.connections[c].delivery(i))

    def completion(self, m: int) -> Waits:
        """What a step at the sender waits for that follows message `m`."""
        if m in self._local_number:
            return Waits((self._local_number[m],))
        c, i = self._place[m]
        return self._translate(c, self.connections[c].completion(i))


class RendezvousCollective(Collective):
    """A collective in which the receivers send a clear-to-send for each chunk.

    Every chunk and every CTS is a flow of its own, with the transport of the collective. Its flow
    ID is `first_flow` plus its number in `plan.messages`. As in Days, a copy takes a number too, so the
    next collective starts at `first_flow + plan.count`. The attributes `started`, `received` and `acked` of `Collective` count these messages.
    For the messages of the schedule that you passed, use `message_received` and `message_acked`:

    * `message_received[m]` fires when the receiver has consumed the whole message m.
    * `message_acked[m]` fires when the sender has the last ACK of it.

    `done` waits for all ACKs and for the last buffer to be emptied.

    Parameters
    ----------
    net, messages, hosts, tcp, first_flow, compute, roce, nvlink
        as in `Collective`. With `nvlink`, messages inside a server need no CTS.
    rendezvous: Rendezvous or None
        the buffers and the CTS messages. Defaults to None, which is `Rendezvous()`.
    enter: sequence of simpy.Event or None
        for each rank the event at which it enters the collective. Before that it sends nothing, and
        no CTS either. Defaults to None: when its compute is over. Not with `compute`.
    finish: float or None
        absolute, exclusive stop time in seconds, as for `ConstantSource`. As in Days, a copy that would
        end later does not start, and takes no packet ID. Defaults to None.
    """

    def __init__(
        self,
        net: Network,
        messages: Sequence[Message],
        hosts: Sequence[Hashable],
        tcp: _Pair[TCPPacketGenerator, TCPSink] = _tcp,
        *,
        rendezvous: Rendezvous | None = None,
        enter: Sequence[simpy.Event] | None = None,
        roce: Callable[[Flow, Host, Host], Any] | None = None,
        nvlink: NVLink | None = None,
        first_flow: int = 0,
        compute: float = 0,
        finish: float | None = None,
    ) -> None:
        self.rendezvous = config = Rendezvous() if rendezvous is None else rendezvous
        if enter is not None and (compute or len(enter) != len(hosts)):
            raise ValueError("Give enter one event for each rank, and no compute.")
        if config.cts_priority is not None and roce is None:
            raise ValueError("cts_priority needs RoCE.")

        def crosses(src: int, dst: int) -> bool:
            """With NVLink, a message inside a server does not use the network."""
            nodes = net.graph.nodes
            return nvlink is None or nodes[hosts[src]]["server"] != nodes[hosts[dst]]["server"]

        self.plan = Plan(messages, config, crosses)
        self._enter = enter
        self._finish_ns = None if finish is None else to_ns(finish)

        # The flows that carry a CTS, for the functions with which queues classify packets.
        self.cts_flows = {first_flow + i for i, t in enumerate(self.plan.tasks) if t.kind == CTS}

        super().__init__(
            net,
            self.plan.messages,
            hosts,
            tcp,
            first_flow=first_flow,
            compute=compute,
            roce=None if roce is None else self._with_priority(roce),
            nvlink=nvlink,
        )

    def _with_priority(self, roce: Callable[[Flow, Host, Host], Any]) -> Any:
        """Put the priority of the CTS on the senders that `roce` makes for it."""

        def make(flow: Flow, src: Host, dst: Host) -> Any:
            sender, sink = roce(flow, src, dst)
            priority = self.rendezvous.cts_priority
            if priority is not None and flow.fid in self.cts_flows:
                if src.pfc is not None and src.pfc.priority is None:
                    raise ValueError("cts_priority needs a PFC with a priority function.")
                sender.priority = priority
            return sender, sink

        return make

    def _start_messages(
        self,
        net: Network,
        hosts: Sequence[Hashable],
        first_flow: int,
        local: dict[int, LocalTransfer],
    ) -> None:
        env = self._env

        # When each rank enters. Without an entry it does so at once.
        self._gates: dict[Host, simpy.Event] = dict(self._compute_done)
        if self._enter is not None:
            self._gates.update(zip(self._hosts, self._enter, strict=True))

        # One event per buffer that takes time to empty.
        self._copied = {
            Task(COPY, i, c): env.event()
            for c, connection in enumerate(self.plan.connections)
            for i in range(len(connection.chunks))
            if self.rendezvous.consume_ns
        }
        super()._start_messages(net, hosts, first_flow, local)

        # A copy sends nothing, so it comes after the messages in a tie.
        for task in sorted(self._copied):
            env.process(self._copy(task))

        numbers = range(self.plan.original_count)
        self.message_received = [self._when(self.plan.delivery(m)) for m in numbers]
        self.message_acked = [self._when(self.plan.completion(m), acked=True) for m in numbers]

        # At `done` all events above have fired too.
        ends = [*self._copied.values(), *self.message_received, *self.message_acked]
        self.done = env.all_of([self.done, *ends])

    def _when(self, waits: Waits, *, acked: bool = False) -> simpy.Event:
        """Fire once all of `waits` are over, with the time as the value."""
        env = self._env
        ends = self.acked if acked else self.received
        events = [ends[i] for i in waits.messages] + [self._copied[t] for t in waits.copies]
        result = env.event()

        def fire(_: simpy.Event) -> None:
            result.succeed(env.now)

        condition = env.all_of(events)
        assert condition.callbacks is not None
        condition.callbacks.append(fire)
        return result

    def _ready(self, m: Message) -> simpy.Event | None:
        """Wait for the messages in `after`, for buffers, and for the rank to enter."""
        waits: list[simpy.Event] = []
        if self.plan.enters[m.id]:
            gate = self._gates.get(self._hosts[m.src])
            if gate is not None:
                waits.append(gate)
        for p in m.after:
            sent = self._messages[p].src == m.src
            waits.append(self.acked[p] if sent else self.received[p])
        waits += [self._copied[task] for task in self.plan.copies[m.id]]
        return self._env.all_of(waits) if waits else None

    def _copy(self, task: Task) -> Generator[simpy.Event]:
        """Empty one buffer, once its chunk is there and the buffer before it is empty."""
        env = self._env
        needs = self.plan.connections[task.connection].copy(task.chunk)
        chunk = self.plan.number[task._replace(kind=DATA)]
        before = [self._copied[task._replace(chunk=i)] for i in needs.copied]
        yield env.all_of([self.received[chunk], *before])

        end = to_ns(env.now) + self.rendezvous.consume_ns
        if self._finish_ns is not None and end >= self._finish_ns:
            return

        # A delay at the receiver, like a compute: it takes a packet ID and an event key.
        host = self._hosts[self._messages[chunk].dst]
        host.next_packet_id()
        yield ScheduledEvent(env, end, TIMER, host.origin.draw())
        self._last_completion = max(self._last_completion, seconds(end))
        self._copied[task].succeed(env.now)
