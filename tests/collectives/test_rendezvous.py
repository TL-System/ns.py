"""Clear-to-send: worked cases, computed by hand from the source of NCCL v2.32.7-1.

Chunks are numbered from 0 over a connection. Most cases use slots of 1,000 bytes.
"""

from dataclasses import dataclass, replace
from itertools import pairwise
from random import Random

import networkx as nx
import pytest
import simpy

from ns.collectives import (
    all_to_all,
    double_tree_all_reduce,
    ring_all_reduce,
    ring_broadcast,
    send_recv,
)
from ns.collectives.message import Message
from ns.collectives.nvlink import NVLink
from ns.collectives.rendezvous import (
    CTS,
    DATA,
    Connection,
    Needs,
    Plan,
    Rendezvous,
    RendezvousCollective,
    Task,
)
from ns.collectives.runner import Collective
from ns.flow.cc import TCPReno
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sack import SackSink, SackTCP
from ns.packet.tcp_sink import TCPSink
from ns.scheduler.pfc import PFC
from ns.topos.network import Network
from ns.utils.recorder import Tap
from ns.utils.schedule import seconds, to_ns
from tests.collectives.rendezvous_counters import ReceiverEnd, SenderEnd

# Four slots, emptied at once. Two slots. Two slots, each emptied in 50 ns.
FOUR = Rendezvous(slots=4, chunk_bytes=1000)
TWO = Rendezvous(slots=2, chunk_bytes=1000)
SLOW = Rendezvous(slots=2, chunk_bytes=1000, consume_ns=50)


# 1. Chunks


def test_chunks_of_the_default_size() -> None:
    assert Rendezvous().chunks(2_500_000) == [1_048_576, 1_048_576, 402_848]


@pytest.mark.parametrize(
    ("size", "chunks"),
    [(3000, [1000, 1000, 1000]), (3001, [1000, 1000, 1000, 1]), (1, [1])],
)
def test_no_empty_chunk(size: int, chunks: list[int]) -> None:
    assert FOUR.chunks(size) == chunks


def test_two_messages_on_one_connection() -> None:
    chunks = Connection(FOUR, [2500, 800]).chunks
    assert [(message, size) for message, _, size in chunks] == [
        (0, 1000),
        (0, 1000),
        (0, 500),
        (1, 800),
    ]


# 2. The receiver of the counters


def receiver(posted=0, arrived=(), consumed=0, copying=False, *, slots=4, consume=0, count=6):
    return ReceiverEnd(slots, consume, count, True, posted, set(arrived), consumed, copying)


def state(end):
    return end.posted, end.arrived, end.consumed, end.copying


@pytest.mark.parametrize(("count", "posted"), [(6, 4), (2, 2)])
def test_a_cts_for_each_slot_at_the_entry(count: int, posted: int) -> None:
    end = ReceiverEnd(4, 0, count)
    assert end.enter() == [("cts", i) for i in range(posted)]
    assert state(end) == (posted, set(), 0, False)


def test_a_delivered_chunk_frees_its_slot() -> None:
    end = receiver(4)
    assert end.delivered(0) == [("cts", 4)]
    assert state(end) == (5, set(), 1, False)


def test_slots_are_freed_in_order() -> None:
    end = receiver(4)
    assert end.delivered(1) == []
    assert state(end) == (4, {1}, 0, False)
    assert end.delivered(0) == [("cts", 4), ("cts", 5)]
    assert state(end) == (6, set(), 2, False)
    # The last chunks need no further CTS.
    assert end.delivered(2) == []
    assert state(end) == (6, set(), 3, False)


def test_a_slow_receiver_empties_one_slot_at_a_time() -> None:
    end = receiver(2, slots=2, consume=50, count=4)
    assert end.delivered(0) == [("copy", 0)]
    assert end.delivered(1) == []
    assert state(end) == (2, {0, 1}, 0, True)
    assert end.copied() == [("copy", 1), ("cts", 2)]
    assert state(end) == (3, {1}, 1, True)


# 3. The sender of the counters


def sender(ready=0, granted=(), started=0, acked=(), done=0, *, slots=4, count=6):
    return SenderEnd(slots, count, ready, set(granted), started, set(acked), done)


def test_no_data_leaves_without_a_cts() -> None:
    end = sender()
    assert end.data(3) == []
    assert end.cts(0) == [("send", 0)]
    assert end == sender(3, started=1)


def test_a_cts_that_arrives_early_waits_for_the_one_before() -> None:
    end = sender(3)
    assert end.cts(1) == []
    assert end.cts(0) == [("send", 0), ("send", 1)]
    assert end == sender(3, started=2)


def test_the_cts_came_first() -> None:
    assert sender(granted=[0, 1]).data(3) == [("send", 0), ("send", 1)]


def test_the_sender_needs_a_slot_too() -> None:
    end = sender(4, started=2, slots=2, count=4)
    assert end.cts(2) == []
    # Completions count in order.
    assert replace(end, acked=set(), granted=set(end.granted)).ack(1) == []
    assert end.ack(0) == [("send", 2)]
    assert end == sender(4, started=3, done=1, slots=2, count=4)


def test_a_cts_and_an_ack_at_one_instant_in_either_order() -> None:
    ends = [sender(4, started=2, slots=2, count=4) for _ in range(2)]
    ends[0].cts(2)
    ends[0].ack(0)
    ends[1].ack(0)
    ends[1].cts(2)
    assert ends[0] == ends[1]


# 4. Predecessors


def test_what_each_task_waits_for() -> None:
    connection = Connection(FOUR, [3000, 3000])
    assert connection.data(5) == Needs(messages=(0, 1), granted=(2, 3, 4, 5), acked=(0, 1))
    assert connection.cts(5) == Needs(delivered=(0, 1))
    assert connection.cts(3) == Needs(enter=True)
    assert connection.data(0) == Needs(messages=(0,), granted=(0,))

    # A step that waited for message 1 waits for its three chunks and the one before them.
    assert connection.delivery(1) == Needs(delivered=(2, 3, 4, 5))
    assert connection.completion(0) == Needs(acked=(0, 1, 2))


def test_what_a_slow_receiver_waits_for() -> None:
    connection = Connection(SLOW, [4000])
    assert connection.cts(2) == Needs(copied=(0,))
    assert connection.copy(1) == Needs(delivered=(1,), copied=(0,))
    assert connection.delivery(0) == Needs(copied=(3,))


# 5. Whole connections in time


@dataclass
class Row:
    posted: int = 0
    started: int = 0
    delivered: int = 0
    copied: int = 0


def timeline(config, sizes, cts, data, ack, enter=0, ready=lambda message: 0):
    """When each CTS leaves, and its chunk starts and is delivered.

    A CTS takes `cts` ns, a chunk `data` ns and an acknowledgement `ack` ns, whatever else is on the
    way. The predecessors alone decide the times.
    """
    connection = Connection(config, sizes)
    rows: list[Row] = []
    for i in range(len(connection.chunks)):
        row = Row()
        rows.append(row)
        needs = connection.cts(i)
        waits = [rows[j].delivered for j in needs.delivered] + [enter * needs.enter]
        row.posted = max(waits + [rows[j].copied for j in needs.copied])

        needs = connection.data(i)
        waits = [ready(m) for m in needs.messages]
        waits += [rows[j].posted + cts for j in needs.granted]
        row.started = max(waits + [rows[j].delivered + ack for j in needs.acked])

        row.delivered = row.started + data
        before = [rows[j].copied for j in connection.copy(i).copied]
        row.copied = max([row.delivered, *before]) + config.consume_ns
    return [(row.posted, row.started, row.delivered) for row in rows]


@pytest.mark.parametrize(
    ("arguments", "options", "rows"),
    [
        # Both ranks enter at 0. Two slots give two chunks for each round trip.
        ((TWO, [4000], 10, 100, 10), {}, [(0, 10, 110)] * 2 + [(110, 120, 220)] * 2),
        # The receiver enters at 500: the sender waits for it.
        ((TWO, [2000], 10, 100, 10), {"enter": 500}, [(500, 510, 610)] * 2),
        # The data is late, at 300: the CTS costs nothing.
        ((TWO, [2000], 10, 100, 10), {"ready": lambda message: 300}, [(0, 300, 400)] * 2),
        # A slot is emptied in 50 ns, one after the other: slot 0 at 160 and slot 1 at 210.
        ((SLOW, [4000], 10, 100, 10), {}, [(0, 10, 110)] * 2 + [(160, 170, 270), (210, 220, 320)]),
        # One slot. The acknowledgement at 170, not the CTS at 120, lets chunk 1 start.
        (
            (Rendezvous(slots=1, chunk_bytes=1000), [2000], 10, 100, 60),
            {},
            [(0, 10, 110), (110, 170, 270)],
        ),
        # Two messages of one chunk. The second starts at once when its data is there, at 400.
        (
            (TWO, [1000, 1000], 10, 100, 10),
            {"ready": lambda message: 400 * message},
            [(0, 10, 110), (0, 400, 500)],
        ),
    ],
)
def test_timeline(arguments, options, rows) -> None:
    assert timeline(*arguments, **options) == rows


# 6. A ring all-reduce over the network: three ranks and 9,000 bytes


def test_a_ring() -> None:
    messages = ring_all_reduce(3, 9000)
    plan = Plan(messages, FOUR)
    # Four steps of 3,000 bytes on each of three connections.
    assert [(g[0].channel, g[0].src, g[0].dst) for g in plan._groups] == [
        (0, 0, 1),
        (0, 1, 2),
        (0, 2, 0),
    ]
    assert [(m.reduce, m.size) for m in plan._groups[0]] == [
        (True, 3000),
        (True, 3000),
        (False, 3000),
        (False, 3000),
    ]
    # 12 messages of three chunks, each with its CTS.
    assert len(plan.messages) == 72


# 7. Refusals


def test_a_collective_inside_one_server_is_refused() -> None:
    with pytest.raises(ValueError, match="crosses the network"):
        Plan(ring_all_reduce(3, 9000), FOUR, lambda src, dst: False)


@pytest.mark.parametrize(
    "options",
    [
        {"slots": 0},
        {"slots": 33},
        {"chunk_bytes": 0},
        {"cts_bytes": 0},
        {"cts_priority": 8},
        {"consume_ns": -1},
    ],
)
def test_wrong_settings_are_refused(options: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="must be"):
        Rendezvous(**options)


def test_the_largest_settings_are_allowed() -> None:
    Rendezvous(slots=32, chunk_bytes=1000, cts_priority=7)


# 8. Priority and ties (the priority is in the whole runs below)


def test_the_order_in_ties() -> None:
    first = [Task(CTS, 0, 0), Task(CTS, 0, 1), Task(CTS, 1, 0), Task(CTS, 1, 1), Task(DATA, 0, 0)]
    assert all(a < b for a, b in pairwise(first))
    # The numbers of the messages, and so the flow IDs, follow it.
    plan = Plan([Message(0, 0, 1, 2000, ()), Message(1, 0, 2, 2000, ())], FOUR)
    assert plan.tasks[:5] == first


def test_messages_inside_a_server_have_the_first_numbers() -> None:
    """Ranks 0 and 1 share a server, and so do 2 and 3. The order is that of the flows in Days."""
    schedule = ring_all_reduce(4, 8000)
    config = Rendezvous(slots=2, chunk_bytes=1000, consume_ns=5)
    plan = Plan(schedule, config, lambda src, dst: src // 2 != dst // 2)
    local = [m for m in schedule if m.src // 2 == m.dst // 2]
    assert [(m.src, m.dst, m.offset) for m in plan.messages[:12]] == [
        (m.src, m.dst, m.offset) for m in local
    ]
    # Connection 0 goes from rank 1 to 2 and connection 1 from rank 3 to 0. Each has 12 chunks.
    pairs = [(i, c) for i in range(12) for c in range(2)]
    assert plan.tasks[12:] == [Task(kind, *pair) for kind in (CTS, DATA) for pair in pairs]
    assert [(m.src, m.dst) for m in plan.messages[12:14]] == [(2, 1), (0, 3)]
    # The copies take the last 24 numbers. Without a time to empty a buffer there are none.
    assert (len(plan.messages), plan.count) == (60, 84)
    assert Plan(schedule, TWO).count == len(Plan(schedule, TWO).messages)


def test_the_connections_of_a_tree_go_by_channel_and_rank() -> None:
    """First the reductions, by channel and rank, and then what is new in the broadcasts."""
    plan = Plan(double_tree_all_reduce(4, 8000), FOUR)
    firsts = [plan.messages[plan.number[Task(DATA, 0, c)]] for c in range(12)]
    assert [(m.channel, m.src, m.dst) for m in firsts] == [
        *[(0, 1, 2), (0, 2, 0), (0, 3, 2), (1, 0, 1), (1, 1, 3), (1, 2, 1)],
        *[(0, 0, 2), (0, 2, 3), (0, 2, 1), (1, 1, 2), (1, 1, 0), (1, 3, 1)],
    ]


# Whole runs


def star(env: simpy.Environment, names: str, delay_ns: int = 10, **options) -> Network:
    graph = nx.star_graph(["switch", *names])
    graph.add_node("switch", type="switch")
    graph.add_nodes_from(names, type="host", server=0)
    # At 8 Gbit/s a link takes one ns per byte.
    return Network(env, graph, rate=8e9, delay=seconds(delay_ns), **options)


def fired(event: simpy.Event) -> int:
    """The time in ns at which an event of a run fired, which is its value."""
    assert event.value is not None
    return to_ns(event.value)


def check(run: RendezvousCollective, gates: list[int]) -> None:
    """Drive the counters of NCCL with the events of a run, and compare every start.

    `gates` are the times in ns at which the ranks entered.
    """
    plan = run.plan
    config = plan.config

    for c, connection in enumerate(plan.connections):
        group = plan._groups[c]
        count = len(connection.chunks)
        numbers = {(t.kind, t.chunk): i for i, t in enumerate(plan.tasks) if t.connection == c}

        def time(kind: int, i: int, events, numbers=numbers) -> int:
            return fired(events[numbers[kind, i]])

        # Every event at the two ends, by its time.
        at_receiver = [(gates[group[0].dst], 0, "enter", 0)]
        at_sender = []
        for i in range(count):
            at_receiver.append((time(DATA, i, run.received), 1, "delivered", i))
            at_sender.append((time(CTS, i, run.received), 0, "cts", i))
            at_sender.append((time(DATA, i, run.acked), 0, "ack", i))
            if config.consume_ns:
                copied = next(e for t, e in run._copied.items() if t[1:] == (i, c))
                at_receiver.append((fired(copied), 0, "copied", i))
        for k, m in enumerate(group):
            # When the data of message k is there, by the rules of the collective.
            ready = 0 if m.after else gates[m.src]
            for p in m.after:
                previous = plan._original[p]
                event = run.message_acked[p] if previous.src == m.src else run.message_received[p]
                ready = max(ready, fired(event))
            at_sender.append((ready, 0, "data", connection.ends[k]))

        ends = {
            CTS: (ReceiverEnd(config.slots, config.consume_ns, count), at_receiver, "cts"),
            DATA: (SenderEnd(config.slots, count), at_sender, "send"),
        }
        for kind, (end, events, name) in ends.items():
            started = {}
            for now, _, event, i in sorted(events):
                method = getattr(end, event)
                actions = method() if event in ("enter", "copied") else method(i)
                started |= {j: now for action, j in actions if action == name}
            assert started == {i: to_ns(run.started[numbers[kind, i]]) for i in range(count)}


@pytest.mark.parametrize("keyword", [True, False], ids=["keyword", "positional"])
def test_tcp_factory_carries_both_cts_and_data(keyword: bool) -> None:
    env = simpy.Environment()
    net = star(env, "abcd")
    messages = ring_all_reduce(4, 16_000)
    hosts = list("abcd")
    sinks = {}

    def tcp(flow, src, dst):
        sink = sinks[flow.fid] = SackSink(env, host=dst)
        return SackTCP(env, flow, TCPReno(mss=1000), host=src), sink

    if keyword:
        run = RendezvousCollective(net, messages, hosts, tcp=tcp)
    else:
        run = RendezvousCollective(net, messages, hosts, tcp)
    env.run(until=run.done)
    for message in run.plan.messages:
        assert sinks[message.id].bytes_delivered == message.size


def test_two_slots_give_two_chunks_for_each_round_trip() -> None:
    env = simpy.Environment()
    run = RendezvousCollective(star(env, "ab"), send_recv(2, 4000), ["a", "b"], rendezvous=TWO)
    env.run(until=run.done)
    check(run, [0, 0])
    started = [to_ns(run.started[i]) for i in range(8)]
    # A CTS takes 64 + 10 ns on each of the two links. The second one waits for the first.
    assert started[:2] == [0, 0]
    assert started[4:6] == [148, 212]
    # The next two leave when a chunk has arrived.
    assert started[2:4] == [fired(run.received[i]) for i in (4, 5)]
    assert run.message_received[0].value == run.received[7].value
    assert run.message_acked[0].value == run.completion_time


def test_a_late_receiver_holds_the_sender_back() -> None:
    env = simpy.Environment()
    enter = [env.timeout(0), env.timeout(seconds(500))]
    run = RendezvousCollective(
        star(env, "ab"), send_recv(2, 1000), ["a", "b"], rendezvous=TWO, enter=enter
    )
    env.run(until=run.done)
    check(run, [0, 500])
    assert [to_ns(run.started[i]) for i in (0, 1)] == [500, 648]


def test_a_late_sender_does_not_wait_for_a_cts() -> None:
    env = simpy.Environment()
    enter = [env.timeout(seconds(5000)), env.timeout(0)]
    run = RendezvousCollective(
        star(env, "ab"), send_recv(2, 1000), ["a", "b"], rendezvous=TWO, enter=enter
    )
    env.run(until=run.done)
    check(run, [5000, 0])
    assert to_ns(run.started[1]) == 5000


def test_a_slow_receiver_holds_the_next_cts_back() -> None:
    env = simpy.Environment()
    run = RendezvousCollective(star(env, "ab"), send_recv(2, 4000), ["a", "b"], rendezvous=SLOW)
    env.run()
    check(run, [0, 0])
    first = fired(run.received[4])
    assert to_ns(run.started[2]) == first + 50
    # The collective ends when the last buffer is empty, or with the last ACK if that is later.
    last = max(fired(run.received[7]) + 50, fired(run.acked[7]))
    assert to_ns(run.completion_time) == last


def test_a_copy_takes_a_packet_id_after_the_ack_unless_it_ends_too_late() -> None:
    """The last packet of a chunk is acknowledged first. Then the copy takes the next ID, or none."""

    def replies(finish_ns: int | None) -> tuple[list[int], int]:
        env = simpy.Environment()
        net = star(env, "ab")
        port = net.ports["b", "switch"]
        wire, ids = port.out, []

        def put(packet: Packet):
            ids.append(packet.uid)
            return wire.put(packet)

        port.out = Tap(put)
        finish = None if finish_ns is None else seconds(finish_ns)
        options: dict = {"rendezvous": SLOW, "finish": finish}
        run = RendezvousCollective(net, send_recv(2, 1000), ["a", "b"], **options)
        env.run()
        ends = [event.triggered for event in run._copied.values()]
        assert ends == [finish_ns != arrived + 50]
        # The IDs of a host go up in steps of the number of hosts and ports.
        first, second = (net.hosts["b"].next_packet_id() for _ in range(2))
        return ids, (first - ids[-1]) // (second - first)

    env = simpy.Environment()
    run = RendezvousCollective(star(env, "ab"), send_recv(2, 1000), ["a", "b"], rendezvous=SLOW)
    env.run()
    arrived = fired(run.received[1])
    ids, steps = replies(None)
    assert steps == 2
    assert replies(arrived + 51) == (ids, 2)
    # The stop time is exclusive, so a copy that ends then does not start.
    assert replies(arrived + 50) == (ids, 1)


@pytest.mark.parametrize("consume_ns", [0, 700])
@pytest.mark.parametrize("slots", [1, 2, 4])
@pytest.mark.parametrize("kind", ["ring", "broadcast", "all_to_all"])
def test_every_start_agrees_with_the_counters(kind: str, slots: int, consume_ns: int) -> None:
    """Rings, forwarding and a shared link, with a queue that drops packets."""
    rng = Random(f"{kind} {slots} {consume_ns}")
    env = simpy.Environment()
    net = star(env, "abcd", buffer_size=6)
    schedule = {
        "ring": ring_all_reduce(4, 40_000),
        "broadcast": ring_broadcast(4, 30_500),
        "all_to_all": all_to_all(4, 60_000),
    }[kind]
    gates = [rng.randrange(20_000) for _ in range(4)]
    config = Rendezvous(slots=slots, chunk_bytes=3000, consume_ns=consume_ns)
    run = RendezvousCollective(
        net,
        schedule,
        list("abcd"),
        rendezvous=config,
        enter=[env.timeout(seconds(t)) for t in gates],
    )
    env.run()
    check(run, gates)
    assert sum(
        m.size for m, t in zip(run.plan.messages, run.plan.tasks, strict=True) if t.kind == DATA
    ) == (sum(m.size for m in schedule))


def test_a_lost_cts_is_sent_again_by_its_transport() -> None:
    env = simpy.Environment()
    net = star(env, "ab")
    port = net.ports["b", "switch"]
    wire = port.out
    lost: list[Packet] = []

    def put(packet: Packet):
        # The first packet of b is the CTS of chunk 0.
        if not lost:
            lost.append(packet)
            return None
        return wire.put(packet)

    port.out = Tap(put)
    run = RendezvousCollective(net, send_recv(2, 2000), ["a", "b"], rendezvous=TWO)
    env.run()
    check(run, [0, 0])
    assert (lost[0].flow_id, lost[0].size) == (0, 64)
    # The CTS of chunk 1 arrived long before, but the chunks start in order.
    assert fired(run.received[1]) < 1000
    assert run.started[2] == run.started[3] > 1


def roce(priority: int):
    def make(flow, src, dst):
        sink = RoCESink(dst.env, host=dst, size=flow.size)
        sender = RoCEPacketGenerator(
            src.env, flow, host=src, sink=sink, mtu=1000, rto=1e-3, priority=priority
        )
        return sender, sink

    return make


@pytest.mark.parametrize(("setting", "priority"), [(None, 3), (6, 6)])
def test_the_priority_of_a_cts(setting: int | None, priority: int) -> None:
    env = simpy.Environment()
    pfc = PFC(100_000, 50_000, 200_000, priority=lambda packet: 3)
    net = star(env, "ab", pfc=pfc)
    seen = {}

    def make(flow, src, dst):
        sender, sink = roce(3)(flow, src, dst)
        seen[flow.fid] = sender
        return sender, sink

    config = Rendezvous(slots=2, chunk_bytes=1000, cts_priority=setting)
    run = RendezvousCollective(
        net, send_recv(2, 2000), ["a", "b"], rendezvous=config, roce=make, first_flow=10
    )
    env.run()
    check(run, [0, 0])
    assert run.cts_flows == {10, 11}
    assert [seen[fid].priority for fid in (10, 11, 12, 13)] == [priority, priority, 3, 3]


def test_a_priority_needs_roce() -> None:
    env = simpy.Environment()
    with pytest.raises(ValueError, match="RoCE"):
        RendezvousCollective(
            star(env, "ab"), send_recv(2, 1), ["a", "b"], rendezvous=Rendezvous(cts_priority=1)
        )


def test_messages_inside_a_server_have_no_cts() -> None:
    env = simpy.Environment()
    net = star(env, "abcd")
    for name, server in zip("abcd", (0, 0, 1, 1), strict=True):
        net.graph.nodes[name]["server"] = server
    messages = ring_all_reduce(4, 8000)
    run = RendezvousCollective(
        net,
        messages,
        list("abcd"),
        rendezvous=TWO,
        nvlink=NVLink(rate=16e9, delay=25e-9),
    )
    env.run()
    check(run, [0] * 4)
    # Six steps on two connections between servers, two chunks in each step.
    kinds = [task.kind for task in run.plan.tasks]
    assert (kinds.count(CTS), kinds.count(DATA), len(kinds)) == (24, 24, 60)
    assert all(event.triggered for event in run.message_received + run.message_acked)


def test_a_huge_buffer_adds_only_the_first_trip() -> None:
    """With one chunk per message and slots for all, only the first CTS costs time."""

    def tcp(flow, src, dst):
        cc = TCPReno(mss=1000, cwnd=50_000)
        return TCPPacketGenerator(src.env, flow, cc, host=src), TCPSink(dst.env, host=dst)

    times = []
    for kind in (Collective, RendezvousCollective):
        env = simpy.Environment()
        run = kind(star(env, "abc"), ring_all_reduce(3, 30_000), list("abc"), tcp)
        env.run()
        times.append(to_ns(run.completion_time))
    # The four CTS messages of the four steps leave together and delay the first chunk by
    # 2 * (64 + 10) ns. The later ones also delay the ACKs or data that follow them on the link.
    assert 148 <= times[1] - times[0] <= 148 + 6 * 64
