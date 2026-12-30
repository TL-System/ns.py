"""Compare collective messages, rank completions and packet CSVs with fresh Days runs.

Use --days BIN --seed N --cases M. Each seed selects one algorithm in a cycle
unless --algorithm NAME fixes it. Replay with the printed algorithm, seed and
--cases 1. The "flows" cases exercise fat-tree ECMP with TCP and constant flows.

The ns.py hierarchy uses whole servers and the double tree groups consecutive
ranks by server. Explicit ring channels use UniformFloor. A ring with the
remainder in its last chunk uses sinks. Days folds a ring on one server into
one timer per rank. These rings share a common start and expose only rank times.
"""

import argparse
import tomllib
from collections import Counter
from collections.abc import Generator, Hashable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import NamedTuple

import networkx as nx
import simpy

from ns import collectives as ops
from ns.collectives import Message
from ns.collectives.nvlink import NVLink
from ns.collectives.runner import Collective
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.constant import ConstantSource
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.topos import rail, routing
from ns.topos.network import Network
from ns.utils.recorder import Recorder
from ns.utils.schedule import TIMER, ScheduledEvent, seconds, to_ns
from ns.utils.splitmix import mix
from scripts.compare_days import Flow as FlowKey
from scripts.compare_days import Table, Transport, first_difference, flow_key
from scripts.days_reference import flow, network, rows, traffic
from tests.collectives.nvlink_reference import times
from tests.exact.random_fabric import DISCIPLINES
from tests.exact.random_rail import (
    attach,
    build,
    ecn_options,
    link_control,
    message,
    packet_counts,
    queue_weights,
    roce_pair,
    run_days,
    tcp_pair,
)
from tests.topos.test_days_network import observe_path

# The names on the left are the recorded cases. The two all-to-alls share
# a Days algorithm but generate very different message sizes.
ALGORITHMS = {
    "ring_allreduce": "RingAllReduce",
    "allgather": "AllGather",
    "reduce_scatter": "ReduceScatter",
    "broadcast": "Broadcast",
    "send_recv": "SendRecv",
    "all_to_all": "AllToAll",
    "seeded_all_to_all": "AllToAll",
    "double_tree": "TreeAllReduce",
    "halving_doubling": "RecursiveAllReduce",
    "hierarchical": "HierarchicalAllReduce",
    "nvls": "NvlsAllReduce",
    "flows": "flows",
}
RINGS = {
    "RingAllReduce": ops.ring_all_reduce,
    "AllGather": ops.ring_all_gather,
    "ReduceScatter": ops.ring_reduce_scatter,
}
FABRICS = ("fat_tree", "switch_tree", "rail", "port", "load")


def placement(rng: Random, name: str, seed: int) -> tuple[str, int, int, int]:
    """Choose the fabric, number of ranks, GPUs per server and broadcast root."""
    fabric = rng.choice(FABRICS)
    root = 0
    if name == "flows":
        return "fat_tree", 6, 1, root
    if name == "hierarchical":
        width = rng.choice([2, 3, 4])
        return rng.choice(["port", "load"]), width * rng.choice([2, 3]), width, root

    if name == "broadcast":
        # While cycling algorithms, advance by one root per cycle. With
        # --algorithm broadcast, a stride of three visits all 20 pairs too.
        roots = [(n, r) for n in range(2, 7) for r in range(n)]
        batch, index = divmod(seed, len(ALGORITHMS))
        n, root = roots[(batch + 3 * index) % len(roots)]
    elif name == "send_recv":
        n = 2
    elif name == "halving_doubling":
        n = rng.choice([2, 4, 8])
    else:
        n = rng.randint(2, 6)

    if name == "nvls":
        return rng.choice(["port", "load"]), n, n, root
    width = rng.randint(2, n) if fabric in ("port", "load") else 1
    return fabric, n, width, root


def topology(
    rng: Random, fabric: str, n: int, width: int, gbps: int, delay: int
) -> tuple[str, list[int]]:
    """Include idle ports in the fabric. Return the hosts in rank order."""
    if fabric == "switch_tree":
        hosts = list(range(n))
        edges = [[h, n] for h in hosts]
        text = f'edges = {edges}\nhosts = {hosts}\n[routing]\npolicy = "ShortestPath"'
        return text, rng.sample(hosts, n)

    if fabric == "fat_tree":
        k = rng.choice([4, 6])
        per_edge = rng.randint(1, k // 2)
        hosts = range(k * k // 2 * per_edge)
        text = f"""[topology]
category = "FatTree"
[topology.fat_tree]
k = {k}
hosts_per_edge = {per_edge}
[routing]
policy = "FatTreeEcmp"
"""
        return text, rng.sample(hosts, n)

    # A single GPU per server puts every transfer on Ethernet. With several,
    # Days sends same-server messages over NVLink automatically.
    servers = (n + width - 1) // width
    nics = rng.choice([d for d in range(1, servers + 1) if servers % d == 0])
    model = "load" if fabric == "load" else "port"
    text = f"""[topology]
category = "SpectrumX"
[topology.spectrum_x]
gpus = {servers * width}
gpus_per_server = {width}
nics_per_asw = {nics}
psws = {rng.randint(1, 4)}
gpu_type = "H100"
nic_rate_bps = {gbps * 10**9}
uplink_rate_bps = {rng.choice([gbps, 5, 13, 25, 80]) * 10**9}
link_delay_ns = {delay}
nvlink_rate_bps = {rng.choice([32, 100, 413, 2400]) * 10**9}
nvlink_delay_ns = {rng.randint(1, 70)}
nvlink_delay_model = "{model}"
[routing]
policy = "SimAiEcmp"
"""
    return text, list(range(n))


def fabric_config(
    rng: Random, seed: int, fabric: str, n: int, width: int, mtu: int, gbps: int
) -> tuple[str, list[int]]:
    """Keep room for control frames. Short uncontrolled queues can lose data and ACKs."""
    delay = rng.randint(1, 500)
    graph, hosts = topology(rng, fabric, n, width, gbps, delay)
    mode = rng.choice(["None", "None", "None", "Pfc", "Credit"])
    link = link_control(rng, mode, mtu, mtu)
    rate = None
    if fabric in ("switch_tree", "fat_tree"):
        rate = gbps * 10**9
        link = f"[link]\npropagation_ns = {delay}\n" + link.removeprefix("[link]\n")

    discipline = rng.choice(["FIFO"] * 6 + list(DISCIPLINES[1:]))
    capacity = rng.choice([0, 0, 1, 1, 2]) if mode == "None" else 0
    switch = queue_weights(rng, discipline)
    if rng.randrange(3) == 0:
        switch += ecn_options(mtu, capacity * mtu)
    text = network(
        graph,
        seed=seed,
        discipline=discipline,
        capacity=capacity,
        switch=switch,
        link=link,
        port_rate=rate,
    )
    # Leave time for repeated TCP backoffs even on a one-packet queue.
    return text.replace("duration = 0.0001", "duration = 1200"), hosts


def plain_flows(rng: Random, hosts: list[int], mtu: int, gbps: int) -> str:
    """Incast from several racks, including an identical pair of TCP flows."""
    dst, *senders = hosts
    repeated = message(rng, senders[0], dst, "TCPReno", mtu, gbps)
    text = repeated * 2 + message(rng, dst, senders[0], "TCPCubic", mtu, gbps)
    params = traffic(6 * mtu, mtu, interval_ns=rng.choice([1, 90, 1000]))
    return text + "".join(flow("PacketDistribution", params, src, dst) for src in senders[1:])


def experts(rng: Random, n: int, mtu: int) -> tuple[int, str]:
    """Vary both the matrix identity and the draws, including sparse dispatches."""
    tokens = rng.choice([1, 2, 4, 8, 16])
    count = n * rng.randint(1, 4)
    topk = rng.randint(1, min(count, 4))
    copy = rng.choice([1, 7, 64, mtu // 2, mtu + 1])
    size = tokens * topk * copy
    return (
        size,
        f"""[collective.alltoall]
seed = {rng.getrandbits(63)}
matrix = {rng.randrange(20)}
group = {rng.randrange(8)}
transpose = {rng.choice(["true", "false"])}
experts = {count}
tokens = {tokens}
topk = {topk}
bytes_per_copy = {copy}
skew = "{rng.choice(["Uniform", "Zipf1"])}"
""",
    )


def shape(
    rng: Random, name: str, hosts: list[int], width: int, root: int, mtu: int
) -> tuple[int, str]:
    """Choose sizes near stripe, packet and rank boundaries, in bytes."""
    n = len(hosts)
    if name == "seeded_all_to_all":
        return experts(rng, n, mtu)
    if name == "nvls":
        heads = rng.sample(range(n), rng.randint(1, n))
        chunk = rng.choice([7, mtu, 16384, 65536])
        # Cover whole rounds and a partial round subject to 16 KiB alignment.
        size = rng.choice(
            [1, chunk, len(heads) * chunk * rng.randint(1, 3) + rng.randint(1, chunk)]
        )
        return (
            size,
            f"""nvls_heads = {heads}
nvls_chunk_bytes = {chunk}
reduce_ns = {rng.randint(1, 300)}
""",
        )

    unit = rng.choice([1, 3, mtu - 1, mtu, mtu + 1, rng.randint(mtu, 4 * mtu)])
    if name == "halving_doubling":
        return n * unit, ""
    if name == "hierarchical":
        return n * unit, f"dimensions = {[width, n // width]}"
    if name == "send_recv":
        return max(2, unit), ""

    extra = rng.choice([0, 1, n - 1])
    if name == "all_to_all":
        return n * unit + extra, ""
    if name == "double_tree":
        stripes = rng.choice([2, 4, 6])
        return stripes * unit + extra, f"tree_channels = {stripes}"

    count = rng.choice([0, 0, 1, 2, 3])
    rings = [rng.sample(hosts, n) for _ in range(count)]
    channels = f"channels = {rings}" if rings else ""
    if name == "broadcast":
        return max(count, unit) + extra, f"root_rank = {root}\n{channels}"
    if rings:
        return n * count * unit + extra, f'{channels}\nchunk = "UniformFloor"'

    # A folded ring implicitly uses one channel per rank.
    minimum = n * n if width == n else n
    return max(minimum, n * unit + extra), f"sinks = {hosts[1:] + hosts[:1]}"


def transport_options(rng: Random) -> tuple[str, str]:
    """Choose a controller and vary the feedback priority on RoCE."""
    transport = rng.choice(["TCPReno", "TCPCubic", "RoCE"])
    if transport == "RoCE":
        return (
            "RoCE",
            f"""[collective.traffic.roce]
congestion_control = "none"
retransmit_timeout_ns = {rng.choice([30000, 50000, 100000])}
feedback_priority = {rng.randrange(2)}""",
        )
    return "TCP", f'[collective.traffic.tcp]\ncc_algorithm = "{transport}"'


def scenario(seed: int, name: str) -> str:
    """Create one exchange, two independent ones, or two joined at each rank."""
    rng = Random(seed)
    fabric, n, width, root = placement(rng, name, seed)
    mtu = rng.choice([256, 512, 1000, 1500, rng.randint(128, 2000)])
    # Days uses bytes for the MTU and bits/s for rates. Scale Gbit/s by 10**9.
    gbps = rng.choice([8, 11, 16, 25, 40, 100])
    text, hosts = fabric_config(rng, seed, fabric, n, width, mtu, gbps)
    if name == "flows":
        return text + plain_flows(rng, hosts, mtu, gbps)
    if name not in ("hierarchical", "double_tree"):
        rng.shuffle(hosts)

    before = rng.choice([1, 17, rng.randint(1, 2000)])
    pair = rng.choice(["one", "one", "one", "together", "after"])
    # A folded ring takes one common start time. Other schedules can
    # start their second exchange independently at each rank.
    if pair == "after" and width == n and ALGORITHMS[name] in RINGS:
        pair = "together"

    for i in range(1 if pair == "one" else 2):
        size, options = shape(rng, name, hosts, width, root, mtu)
        transport, settings = transport_options(rng)

        # Separate compute timers make even simultaneous roots visible.
        if i == 1 and pair == "after":
            start = "end0"
        else:
            start = f"start{i}"
            text += f"""[[compute]]
name = "{start}"
hosts = {hosts}
duration_ns = {before}
"""
        text += f"""[[collective]]
name = "exchange{i}"
issue_ordinal = {i}
after = "{start}"
collective_type = "{ALGORITHMS[name]}"
flow_type = "{transport}"
flow_count = {n}
sources = {hosts}
priority = {rng.randrange(2)}
{options}
[collective.traffic]
{traffic(size, mtu)}
{settings}
[[compute]]
name = "end{i}"
after = "exchange{i}"
hosts = {hosts}
duration_ns = {rng.randint(1, 1000)}
"""
    # On some fat trees, also make ordinary flows contend with the
    # collective. Their flow IDs come first, so they shift queue classes.
    if fabric == "fat_tree" and rng.randrange(2):
        text += plain_flows(rng, hosts, mtu, gbps)
    return text


def schedule(spec: Table, width: int) -> list[Message]:
    """Translate Days host orders to rank orders for the ns.py schedule builders."""
    name = spec["collective_type"]
    hosts = spec["sources"]
    n = len(hosts)
    size = spec["traffic"]["size"]
    channels = None
    if "channels" in spec:
        channels = [[hosts.index(h) for h in ring] for ring in spec["channels"]]

    if name in RINGS:
        return RINGS[name](n, size, channels=channels)
    if name == "Broadcast":
        return ops.ring_broadcast(n, size, spec["root_rank"], channels=channels)
    if name == "SendRecv":
        return ops.send_recv(n, size)
    if name == "AllToAll":
        if "alltoall" not in spec:
            return ops.all_to_all(n, size)
        matrix = spec["alltoall"].copy()
        matrix["experts_per_rank"] = matrix.pop("experts") // n
        del matrix["bytes_per_copy"]  # size already counts every token copy.
        return ops.expert_all_to_all(n, size, **matrix)
    if name == "TreeAllReduce":
        return ops.double_tree_all_reduce(
            n, size, channels=spec["tree_channels"], gpus_per_server=width
        )
    if name == "RecursiveAllReduce":
        return ops.halving_doubling_all_reduce(n, size)
    if name == "HierarchicalAllReduce":
        return ops.hierarchical_all_reduce(n, size, spec["dimensions"][0])
    assert name == "NvlsAllReduce"
    return ops.nvls_all_reduce(
        n,
        size,
        heads=spec["nvls_heads"],
        chunk_bytes=spec["nvls_chunk_bytes"],
        reduce=seconds(spec["reduce_ns"]),
    )


@dataclass
class Exchange:
    """One declaration and the flow numbers Days assigns in issue order."""

    spec: Table
    key: FlowKey
    messages: list[Message]
    first: int
    ids: list[int]
    folded: bool


def exchanges(config: Table, flows: list[FlowKey]) -> list[Exchange]:
    """Number the messages and reserve the holes for NVLS reduction timers."""
    rail_spec = config.get("topology", {}).get("spectrum_x", {})
    per_server = rail_spec.get("gpus_per_server", 1)
    result = []
    for spec in config.get("collective", []):
        hosts = spec["sources"]
        n = len(hosts)
        # Each message inherits this transport and these PFC priorities.
        key = flow_key(spec | {"graph": [hosts[:2]]})
        # The ranks fill whole servers, or each has a server of its own.
        width = 1 if len({h // per_server for h in hosts}) == n else per_server
        messages = schedule(spec, width)
        first = len(flows)
        count = len(messages)
        folded = spec["collective_type"] in RINGS and width == n
        if folded:
            count = 0

        timers = set()
        if "nvls_heads" in spec:
            # Within each stripe the head has a timer in place of an upward send.
            for m in messages:
                if m.reduce:
                    timers.add(first + (m.channel - n) * n + m.dst)
            count += len(timers)
        ids = [i for i in range(first, first + count) if i not in timers]
        flows.extend([key] * count)
        result.append(Exchange(spec, key, messages, first, ids, folded))
    return result


def position(spec: Table, m: Message) -> tuple[int, int]:
    """Days' numeric phase and one-based step for a fat-tree collective stage."""
    name = spec["collective_type"]
    n = spec["flow_count"]
    if name == "AllToAll":
        return 2, (m.dst - m.src) % n
    if name == "SendRecv":
        return 3, 1
    if name == "TreeAllReduce":
        return (4 if m.reduce else 5), (m.dst - m.src) % n
    if name == "Broadcast":
        order = spec["channels"][m.channel] if "channels" in spec else spec["sources"]
        root = spec["sources"][spec["root_rank"]]
        return 5, (order.index(spec["sources"][m.src]) - order.index(root)) % n + 1

    # Rings and halving-doubling enumerate every step of one rank together.
    steps = n.bit_length() - 1 if name == "RecursiveAllReduce" else n - 1
    return (0 if m.reduce else 1), m.id % steps + 1


def stage_hash(
    seed: int, exchange: Exchange, m: Message, place: tuple[int, int, int, int] | None = None
) -> int:
    """Mix the input words of Days' generator_seed for a collective, before routing.

    The key uses the whole vector's traffic, even for a one-byte message. Named
    collectives are distinct, so the duplicate ordinal before the phase is zero.

    `place` is the phase, channel, rank and step of a stage that is no message of the schedule.
    """
    key = exchange.key
    channel, rank = m.channel, m.src
    if place is None:
        phase, step = position(exchange.spec, m)
    else:
        phase, channel, rank, step = place
    words = [
        seed ^ int.from_bytes(b"ECMP_HAS") ^ 0x6A09E667F3BCC909,
        int.from_bytes(b"COLLECTI"),
        exchange.spec["flow_count"],
        0,
        phase,
    ]
    if channel:
        words.append(channel << 32)
    words.extend(
        [
            rank,
            step,
            key.start_ns,
            key.interval_ns,
            key.packet_size,
            int.from_bytes(b"BYTES\0\0\0"),
            key.termination[1],
        ]
    )
    if key.roce is not None:
        pair = key.roce
        words.extend(
            [
                int.from_bytes(b"ROCE_QP\0"),
                int.from_bytes(b"NOCCLINE"),
                pair.feedback_priority,
                pair.retransmit_timeout_ns,
                pair.ack_every_packets,
                pair.nack_interval_ns,
                pair.duplicate_ack,
                pair.ack_size_bytes,
            ]
        )
    else:
        # The spelling TPC is part of the Days key.
        words.append(
            int.from_bytes(b"TPC_RENO" if key.transport == Transport.RENO else b"TPC_CUBI")
        )
    return mix(*words)


def link_numbers(net: Network, jobs: list[Exchange]) -> list[int]:
    """Sort directed NVLink lanes among the wires without giving them ports."""
    lanes: set[tuple[int, int]] = set()
    for job in jobs:
        if job.folded:
            continue
        hosts = job.spec["sources"]
        for m in job.messages:
            a, b = hosts[m.src], hosts[m.dst]
            if net.graph.nodes[a]["server"] == net.graph.nodes[b]["server"]:
                lanes.add((a, b))

    # Each GPU's local lanes come before its link to a switch. All switch
    # outputs follow the hosts, so all of them shift by the full lane count.
    outgoing = Counter(a for a, _ in lanes)
    offset = 0
    links = []
    for a, _ in net.ports:
        assert isinstance(a, int)
        offset += outgoing[a]
        links.append(len(links) + offset)
    return links


class RoutedNetwork(Network):
    """Apply ECMP when Collective installs a route, before any message starts."""

    def observe(self, rec: Recorder, config: Table, jobs: list[Exchange]) -> None:
        self.rec = rec
        self.routes: dict[int, tuple[list[int], list[int]]] = {}
        self.router = None
        self.links = None
        self.hashes: dict[int, int] = {}
        policy = config["routing"]["policy"]
        if policy == "SimAiEcmp":
            self.router = rail.ECMP(self.graph)
            self.links = link_numbers(self, jobs)
        elif policy == "FatTreeEcmp":
            for job in jobs:
                for m in job.messages:
                    self.hashes[job.first + m.id] = stage_hash(config["seed"], job, m)

    def route(
        self,
        flow_id: Hashable,
        path: Sequence[Hashable],
        reply_path: Sequence[Hashable] | None = None,
    ) -> None:
        """Keep the shortest path on a switch tree. Hash each ECMP message once."""
        assert isinstance(flow_id, int)
        src, dst = path[0], path[-1]
        assert isinstance(src, int) and isinstance(dst, int)
        if self.router:
            path, reply_path = self.router.routes(src, dst)
        elif flow_id in self.hashes:
            paths = routing.all_shortest_paths(self.graph, src, dst)
            path = routing.fat_tree_ecmp(paths, self.hashes[flow_id])

        super().route(flow_id, path, reply_path)
        data = observe_path(self, self.rec, flow_id, path, egress_links=self.links)
        reply = observe_path(
            self,
            self.rec,
            flow_id,
            reply_path if reply_path is not None else path[::-1],
            feedback=True,
            egress_links=self.links,
        )
        self.routes[flow_id] = data, reply


def run_flows(net: RoutedNetwork, flows: list[FlowKey], seed: int) -> None:
    """Hash explicit flows by their traffic and ordinal among identical flows."""
    hosts = list(net.hosts)
    duplicates = Counter[FlowKey]()
    for fid, key in enumerate(flows):
        src, dst = hosts[key.source], hosts[key.target]
        assert isinstance(src, int) and isinstance(dst, int)
        value = routing.fat_tree_flow_hash(
            key.source,
            key.target,
            seed=seed,
            transport=key.transport.name.lower(),
            initial_delay=seconds(key.start_ns),
            interval=seconds(key.interval_ns),
            packet_size=key.packet_size,
            size=key.termination[1],
            priority=key.priority,
            duplicate=duplicates[key],
        )
        duplicates[key] += 1
        paths = routing.all_shortest_paths(net.graph, src, dst)
        net.route(fid, routing.fat_tree_ecmp(paths, value))
        data, reply = net.routes[fid]
        if key.transport == Transport.CONSTANT:
            net.hosts[dst].receivers[fid] = PacketSink(net.rec.env)
            sender = ConstantSource(
                net.hosts[src],
                key.packet_size,
                seconds(key.interval_ns),
                size=key.termination[1],
                initial_delay=seconds(key.start_ns),
                flow_id=fid,
            )
            sender.out = net.rec.source(net.hosts[src].tx, route=data)
        else:
            attach(net, net.rec, fid, key._replace(source=src, target=dst), data, reply)


class Following(Collective):
    """A second exchange gated by the preceding compute on each rank."""

    gates: list[simpy.Event]
    tree: bool

    def _ready(self, m: Message) -> simpy.Event | None:
        # A tree node needs its own input as well as its children's. This
        # includes the head's first broadcast, but a relay just waits for data.
        if self.tree and (not m.after or self._messages[m.after[0]].reduce):
            # Use one AllOf even for a leaf. Otherwise the leaf would wake in
            # the gate's callback, ahead of an earlier send whose children
            # have already delivered and whose last wait is this same gate.
            children = [self.received[i] for i in m.after]
            return self._env.all_of([self.gates[m.src], *children])

        if not m.after:
            return self.gates[m.src]
        return super()._ready(m)


def start(
    net: RoutedNetwork,
    job: Exchange,
    nvlink: NVLink | None,
    delay: int,
    gates: list[simpy.Event],
) -> Collective:
    """Build the transport endpoints and record packets at creation, even on a drop."""

    def tcp(stream: Flow, src: Host, dst: Host) -> tuple[TCPPacketGenerator, TCPSink]:
        sender, sink = tcp_pair(stream, src, dst, job.key)
        data, reply = net.routes[stream.fid]
        sender.out = net.rec.source(src.tx, route=data, kind="tcp_data")
        sink.out = net.rec.source(dst.tx, route=reply, kind="tcp_ack")
        return sender, sink

    def roce(stream: Flow, src: Host, dst: Host) -> tuple[RoCEPacketGenerator, RoCESink]:
        sender, sink = roce_pair(stream, src, dst, job.key)
        data, reply = net.routes[stream.fid]
        sender.on_frame = net.rec.source(route=data).put
        sink.out = net.rec.source(dst.tx, route=reply)
        return sender, sink

    hosts = list(net.hosts)
    ranks = [hosts[h] for h in job.spec["sources"]]
    kind = Following if gates else Collective
    run = kind(
        net,
        job.messages,
        ranks,
        tcp,
        roce=roce if job.key.roce else None,
        first_flow=job.first,
        compute=seconds(delay),
        nvlink=nvlink,
    )
    # The message processes first inspect the gates when the clock starts.
    if isinstance(run, Following):
        run.gates = gates
        run.tree = job.spec["collective_type"] in ("TreeAllReduce", "NvlsAllReduce")
    return run


class Record(NamedTuple):
    """The same endpoints and vector slice must have the same three times."""

    source: int
    target: int
    offset: int
    size: int
    channel: int
    start_ns: int
    send_ns: int
    receive_ns: int


# Leave an entry for an unfinished send or rank. Even if both sides stall,
# the case should fail rather than count as an equal pair of partial traces.
type Records = dict[int, Record | None]
type Ranks = dict[tuple[int, int], int | None]


def end_marker(
    host: Host, waits: list[simpy.Event], duration: int, ends: Ranks, key: tuple[int, int]
) -> Generator[simpy.Event]:
    """Record this rank's last completion, then spend its post-compute timer ID."""
    env = host.env
    yield env.all_of(waits)
    now = to_ns(env.now)
    ends[key] = now
    host.next_packet_id()
    yield ScheduledEvent(env, now + duration, TIMER, host.origin.draw())


def rank_markers(
    job: Exchange,
    run: Collective,
    hosts: list[Host],
    gates: list[simpy.Event],
    duration: int,
    ends: Ranks,
) -> list[simpy.Event]:
    """Join the sends and receipts of each rank before its post-compute step."""
    markers: list[simpy.Event] = []
    for rank, h in enumerate(job.spec["sources"]):
        waits = [run.acked[m.id] for m in job.messages if m.src == rank]
        if not waits and "alltoall" in job.spec:
            # Sparse dispatch can leave a rank idle. A second timeout at the
            # same instant would run in the arrival phase, ahead of the timer.
            waits.append(gates[rank] if gates else run._compute_done[hosts[h]])
        waits.extend(run.received[m.id] for m in job.messages if m.dst == rank)

        key = job.spec["issue_ordinal"], rank
        ends[key] = None
        marker = end_marker(hosts[h], waits, duration, ends, key)
        markers.append(hosts[h].env.process(marker))
    return markers


def records(job: Exchange, run: Collective) -> Records:
    """Read only real messages. Folded rings expose their rank times alone."""
    hosts = job.spec["sources"]
    result: Records = {}
    for i, fid in enumerate(job.ids):
        m = job.messages[i]
        if not run.acked[i].triggered or not run.received[i].triggered:
            result[fid] = None
            continue
        sent, received = run.acked[i].value, run.received[i].value
        assert sent is not None and received is not None
        result[fid] = Record(
            hosts[m.src],
            hosts[m.dst],
            m.offset,
            m.size,
            m.channel,
            to_ns(run.started[i]),
            to_ns(sent),
            to_ns(received),
        )
    return result


def run_exchanges(net: RoutedNetwork, config: Table, jobs: list[Exchange]) -> tuple[Records, Ranks]:
    """Install every exchange before starting the clock so they share NVLink lanes."""
    env = net.rec.env
    fabric = config.get("topology", {}).get("spectrum_x")
    nvlink = None
    if fabric and fabric["gpus_per_server"] > 1:
        nvlink = NVLink(
            fabric["nvlink_rate_bps"],
            seconds(fabric["nvlink_delay_ns"]),
            mtu=jobs[0].key.packet_size,
            model=fabric["nvlink_delay_model"],
        )

    computes = {c["name"]: c["duration_ns"] for c in config.get("compute", [])}
    hosts = list(net.hosts.values())
    ends: Ranks = {}
    runs = []
    previous: list[simpy.Event] = []
    for i, job in enumerate(jobs):
        after = job.spec["after"]
        gates = previous if after == "end0" else []
        delay = 0 if gates else computes[after]
        run = start(net, job, nvlink, delay, gates)
        runs.append(run)

        previous = rank_markers(job, run, hosts, gates, computes[f"end{i}"], ends)

    # Days includes the final nanosecond. SimPy's deadline is exclusive.
    env.run(until=seconds(to_ns(config["duration"]) + 1))
    result = {}
    for job, run in zip(jobs, runs, strict=True):
        result.update(records(job, run))
    return result, ends


def count_ties(rec: Recorder) -> tuple[int, int]:
    """Count groups of packets competing at one switch output at the same instant."""
    arrivals = Counter[tuple[int, int]]()
    admitted = set()
    dropped = set()
    for _, now, action, node, _ in rec.arrivals:
        if action in ("admitted", "dropped"):
            arrivals[now, node] += 1
            if action == "admitted":
                admitted.add((now, node))
            else:
                dropped.add((now, node))

    # In the intersection, tie order can decide which packet gets the last slot.
    return sum(n > 1 for n in arrivals.values()), len(admitted & dropped)


def simulate(config: Table, output: Path) -> tuple[Records, Ranks, Counter[str]]:
    """Run from the scenario alone, before reading any of Days' output."""
    env = simpy.Environment()
    rec = Recorder(env)
    explicit = sorted(map(flow_key, config.get("flow", [])))
    flows = explicit.copy()
    jobs = exchanges(config, flows)

    graph = None
    if "edges" in config:
        # Custom host h attaches to switch h. Give the switches their own labels.
        n = len(config["hosts"])
        graph = nx.Graph()
        graph.add_nodes_from(range(n), type="host")
        graph.add_nodes_from(range(n, 2 * n + 1), type="switch")
        graph.add_edges_from((u + n, v + n) for u, v in config["edges"])
        graph.add_edges_from((h, h + n) for h in config["hosts"])

    net = build(env, config, flows, graph=graph, network_type=RoutedNetwork)
    assert isinstance(net, RoutedNetwork)
    net.observe(rec, config, jobs)
    run_flows(net, explicit, config["seed"])
    messages, ends = run_exchanges(net, config, jobs)
    rec.write(output)

    counts = packet_counts(rec)
    fabric = config.get("topology", {}).get("spectrum_x")
    if fabric:
        label = fabric["nvlink_delay_model"] if fabric["gpus_per_server"] > 1 else "rail"
    else:
        label = "switch_tree" if graph is not None else "fat_tree"
    counts[label] += 1
    counts["explicit"] = len(explicit)
    counts["collectives"] = len(jobs)
    counts["messages"] = len(messages)
    counts["ranks"] = len(ends)
    counts["packets"] = len(rec.packets)
    counts["marks"] = sum(row.marked for row in rec.packets.values())
    counts["drops"] = sum(row[2] == "dropped" for row in rec.arrivals)

    counts["ties"], counts["split_ties"] = count_ties(rec)
    counts["tied_cases"] = int(counts["ties"] > 0)
    counts["lossy_cases"] = int(counts["drops"] > 0)
    return messages, ends, counts


def time_difference(folder: Path, messages: Records, ends: Ranks, count: int) -> str | None:
    """Compare both ends of local and network messages, then each rank's last join."""
    try:
        observed = times(folder)
    except KeyError as error:
        fid = error.args[0]
        return (
            f"collective.csv flow_id={fid} missing a send or receive time in Days\n"
            f"ns.py {messages.get(fid)}"
        )

    expected = {}
    ranks = {}
    for row in rows(folder, "collective"):
        if row["activated"] != "1":
            continue
        if row["stage_kind"] == "compute":
            # Groups sort by name. end0 and end1 precede the folded rings
            # (exchange...) and start markers. NVLS head timers have separate IDs.
            group = int(row["collective_id"])
            if group < count:
                ranks[group, int(row["rank"])] = int(row["time_ns"])
        else:
            # Local transfers may round to the same times for different sizes.
            fid = int(row["flow_id"])
            expected[fid] = Record(
                int(row["node_id"]),
                int(row["target_node"]),
                int(row["chunk_offset_bytes"]),
                int(row["chunk_bytes"]),
                int(row["channel"]),
                *observed[fid],
            )

    for fid in sorted(expected.keys() | messages.keys()):
        if fid not in expected or expected[fid] != messages.get(fid):
            return (
                f"collective.csv flow_id={fid} differs\n"
                f"Days  {expected.get(fid)}\nns.py {messages.get(fid)}"
            )
    for key in sorted(ranks.keys() | ends.keys()):
        if key not in ranks or ranks[key] != ends.get(key):
            return (
                f"collective.csv exchange={key[0]} rank={key[1]} completion_ns differs\n"
                f"Days  {ranks.get(key)}\nns.py {ends.get(key)}"
            )
    return None


def compare(days: Path, seed: int, name: str) -> Counter[str] | None:
    """Only skip an input when the Days compiler refuses it."""
    text = scenario(seed, name)
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        source = folder / "collective.toml"
        expected, actual = folder / "days", folder / "ns"
        source.write_text(text, encoding="utf-8")
        try:
            if not run_days(days, source, expected, seed):
                return None
            config = tomllib.loads(text, parse_float=Decimal)
            messages, ends, counts = simulate(config, actual)
            diff = first_difference(expected, actual)
            if diff is None and counts["collectives"]:
                diff = time_difference(expected, messages, ends, counts["collectives"])
        except Exception as error:
            error.add_note(f"seed={seed} algorithm={name}\n{text}")
            raise
        if diff is not None:
            raise SystemExit(f"seed={seed} algorithm={name}\n{text}\n{diff}")
        return counts


def algorithm(name: str) -> str:
    """Accept a fixture name or Days' spelling, e.g. double_tree or TreeAllReduce."""
    word = name.lower().replace("-", "").replace("_", "")
    for fixture, days in ALGORITHMS.items():
        if word in (fixture.replace("_", ""), days.lower()):
            return fixture
    return name


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--days", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261227)
    parser.add_argument("--cases", type=int, default=200)
    parser.add_argument(
        "--algorithm",
        type=algorithm,
        choices=ALGORITHMS,
        metavar="NAME",
        help="Choose one of " + ", ".join(ALGORITHMS) + ".",
    )
    args = parser.parse_args()
    if args.cases <= 0:
        parser.error("--cases must be positive")

    if args.seed < 0 or args.seed + args.cases > 2**63:
        parser.error("Use nonnegative seeds that fit in a TOML integer.")

    totals = Counter[str]()
    equal = Counter[str]()
    refused = 0
    for seed in range(args.seed, args.seed + args.cases):
        name = args.algorithm or tuple(ALGORITHMS)[seed % len(ALGORITHMS)]
        counts = compare(args.days, seed, name)
        if counts is None:
            refused += 1
        else:
            totals.update(counts)
            equal[name] += 1

    algorithms = ", ".join(
        f"{k}={equal[k]}" for k in ALGORITHMS if not args.algorithm or k == args.algorithm
    )
    fabrics = ", ".join(f"{k}={totals[k]}" for k in FABRICS)
    unit = "case" if equal.total() == 1 else "cases"
    print(
        f"{equal.total()} {unit} equal byte for byte, {refused} refused. {algorithms}. {fabrics}. "
        f"{totals['collectives']} collectives, {totals['messages']} messages, "
        f"{totals['ranks']} rank completions, {totals['explicit']} explicit flows, "
        f"{totals['packets']} packets, "
        f"{totals['ties']} ties in {totals['tied_cases']} cases, "
        f"{totals['split_ties']} ties with both admissions and drops, "
        f"{totals['drops']} drops in {totals['lossy_cases']} cases, {totals['marks']} marks."
    )


if __name__ == "__main__":
    main()
