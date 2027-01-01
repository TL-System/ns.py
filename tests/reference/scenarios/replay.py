"""Run one scenario file through ns.py and write its packet records.

The files are Days scenarios in TOML, so that both simulators can read the same input. They cover
protocols that the revision of Days in tests/reference/days does not have. Days writes the same
records from them, byte for byte. Write them again with

    uv run --locked python -m tests.reference.scenarios.replay

and review the difference before committing it.
"""

import json
import tomllib
from collections.abc import Callable, Hashable, Sequence
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import Any, cast

import networkx as nx
import simpy

from ns.collectives.message import Message
from ns.collectives.rendezvous import CTS, Plan, Rendezvous, RendezvousCollective
from ns.collectives.runner import Collective
from ns.demux.fib_demux import SprayPorts
from ns.demux.flow_label import LabelPorts
from ns.flow.bbr import BBR
from ns.flow.cc import TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.falcon import Falcon
from ns.flow.flow import Flow
from ns.flow.nscc import NSCC
from ns.flow.plb import PLB
from ns.host.host import Host
from ns.packet.falcon import FalconRoCE, FalconSink
from ns.packet.packet import Packet
from ns.packet.roce_generator import SelectiveRoCE
from ns.packet.roce_sink import SelectiveRoCESink, SwiftSink
from ns.packet.swift import SwiftRoCE
from ns.packet.tcp_sack import SackSink, SackTCP
from ns.scheduler.base import Scheduler
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.trim import Trim
from ns.topos import rail
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, fat_tree_ecmp, spray_flow_key
from ns.utils.recorder import Recorder, Tap, _Record
from ns.utils.schedule import TIMER, ScheduledEvent, call_at, seconds, serialization_ns, to_ns
from scripts.compare_days import Flow as FlowKey
from scripts.compare_days import Table, Transport, flow_key
from tests.exact.random_collective import Exchange, exchanges, stage_hash
from tests.exact.random_rail import build, roce_pair, tcp_pair

FOLDER = Path(__file__).parent
NAMES = sorted(path.stem for path in FOLDER.glob("*.toml"))

# The name of a new congestion control and its table.
type Controls = tuple[str, Table]


class Trace:
    """Record every packet on every link of a network, whatever chooses its route.

    A fixed route, a flow label or a spray index gives the whole route when the packet leaves its
    host. A switch that chooses by its queues decides on arrival, so the route grows link by link.

    A link has the number of its sender in the order of `net.ports`, and a node that of its origin.
    Every output of a switch is a node of its own, but not in an adaptive network, where a node is a
    whole switch.
    """

    def __init__(self, net: Network, env: simpy.Environment) -> None:
        self.net, self.env = net, env
        self.rec = Recorder(env)

        # Rows as lists, because the output that takes a packet is known only after its arrival.
        self.departures: dict[tuple[int, int], list[int]] = {}
        self.arrivals: list[list[Any]] = []

        # In an adaptive network: when each transmission of a switch started, and the arrival that
        # came first at an output in each nanosecond. See `_ranks`.
        self.starts: dict[tuple[int, int], int] = {}
        self.first: dict[tuple[int, int], int] = {}

        # What the hosts hand to their links, for the packets that never leave them.
        self.handed: list[tuple[Packet, int, Hashable]] = []

        # The devices behind each link, for walking the forwarding tables.
        self.links = {edge: link for link, edge in enumerate(net.ports)}
        self.senders = list(net.ports.values())
        for (u, v), device in net.ports.items():
            link = self.links[u, v]
            wire = net.wires[u, v]
            device.out = self._departure(wire, link, v)
            if u in net.hosts:
                self._watch(net.hosts[u], link, v)
            elif net.adaptive and isinstance(device, Scheduler) and device.pfc is not None:
                self._watch_resume(device, link)
            wire.out = self._arrival(wire.out, link, v)
        for u, switch in net.switches.items():
            links = [self.links[u, v] for v in self._neighbors(u)]
            outs = list(switch.demux.outs)
            switch.demux.outs = [
                Tap(self._choice(out, link)) for out, link in zip(outs, links, strict=True)
            ]

    def _neighbors(self, u: Hashable) -> list[Hashable]:
        """The nodes behind the outputs of a switch, by output number."""
        ends = {i: b for (a, b), i in self.net.port_numbers.items() if a == u}
        return [ends[i] for i in range(len(ends))]

    def _route(self, packet: Packet, link: int, node: Hashable) -> list[int]:
        """Follow the tables from the first switch as far as they fix the route."""
        net, route = self.net, [link]
        reply = packet.ack is not None or packet.is_roce_control
        while node in net.switches:
            demux = net.switches[node].demux
            table = demux.feedback if reply else demux.fib
            port = table[packet.flow_id]
            if isinstance(port, LabelPorts):
                port = port.for_packet(packet)
            elif isinstance(port, SprayPorts):
                # A sprayed reply already knows its path, even if it drops on the first hop.
                # Never draw a new path or make an adaptive choice while recording.
                if packet.spray_index is None:
                    break
                port = port.ports[packet.spray_index]
            assert isinstance(port, int)
            following = self._neighbors(node)[port]
            route.append(self.links[node, following])
            node = following
        return route

    def _watch(self, host: Host, link: int, far_end: Hashable) -> None:
        """Note what the queue of a host takes, and the frames that its RoCE senders build."""
        put, register = host.tx.put, host.tx.register

        def queue(packet: Packet) -> Any:
            taken = put(packet)
            self.handed.append((packet, link, far_end))
            return taken

        def place(sender: Any) -> int:
            sender.on_frame = lambda frame: self.handed.append((frame, link, far_end))
            return register(sender)

        host.tx.put, host.tx.register = queue, place

    def _watch_resume(self, port: Scheduler, link: int) -> None:
        """A RESUME can wake an idle output in the same phase as a packet arrival."""
        resume = port.resume

        def release(cls: Hashable) -> None:
            self.first.setdefault((link, to_ns(self.env.now)), len(self.first))
            resume(cls)

        port.resume = release

    def _record(self, packet: Packet, link: int, far_end: Hashable) -> _Record:
        """The row of `packets.csv` for a packet on its first link."""
        # RoCE and Swift packets name their kind, and TCP packets do not. An ACK that
        # reports blocks has an option, so it is longer than the 40 bytes of the headers.
        kind = packet.kind
        if kind == "data" and packet.ack is None:
            kind = "tcp_data"
        elif kind == "data":
            kind = "tcp_sack_ack" if packet.sack_blocks else "tcp_ack"
        record = _Record(packet.flow_id, int(packet.size), kind)
        record.route = self._route(packet, link, far_end)
        return record

    def _departure(self, wire: Any, link: int, far_end: Hashable) -> Tap:
        source_is_host = link < len(self.net.hosts)
        sender = self.senders[link]

        def put(packet: Packet) -> Any:
            assert packet.uid is not None
            if source_is_host:
                assert packet.uid not in self.rec.packets
                self.rec.packets[packet.uid] = self._record(packet, link, far_end)
            now = to_ns(self.env.now)
            self.departures[packet.uid, link] = [packet.uid, now, link, sender.origin.number, -1]
            if self.net.adaptive and not source_is_host:
                self.starts[packet.uid, link] = now - serialization_ns(packet.size, sender.rate)
            return wire.put(packet)

        return Tap(put)

    def _arrival(self, out: Any, link: int, node: Hashable) -> Tap:
        host = self.net.hosts.get(node)

        def put(packet: Packet) -> Any:
            assert packet.uid is not None
            record = self.rec.packets[packet.uid]
            row = [packet.uid, to_ns(self.env.now), "admitted", -1, link]
            self.arrivals.append(row)
            record.hop += 1
            if host is not None:
                delivered = packet.flow_id in host.receivers
                row[2] = "delivered" if delivered else "feedback"
                if packet.trimmed:
                    row[2] = "trimmed"
                row[3] = self.departures[packet.uid, link][4] = host.origin.number
            before = packet.trimmed
            result = out.put(packet)
            if host is None and result is None:
                row[2] = "dropped"
            elif packet.trimmed and not before:
                row[2] = "trimmed"
            record.marked |= packet.ce or (packet.ece and not packet.is_roce_control)
            return result

        return Tap(put)

    def _choice(self, out: Any, link: int) -> Any:
        """The demux has chosen this output. The arrival belongs to it, admitted or not."""

        def put(packet: Packet) -> Any:
            assert packet.uid is not None
            row = self.arrivals[-1]
            assert row[0] == packet.uid
            record = self.rec.packets[packet.uid]
            node = self.senders[link].origin.number
            row[3] = self.departures[packet.uid, row[4]][4] = node
            if len(record.route) == record.hop:
                record.route.append(link)
            assert record.route[record.hop] == link
            self.first.setdefault((link, row[1]), len(self.first))
            return out.put(packet)

        return put

    def _ranks(self) -> dict[tuple[int, int], int]:
        """Number the transmissions of adaptive switches in the order in which they started.

        Two outputs of one switch can finish in one nanosecond. Days then goes by their starts, and
        among equal starts by what made the output ready. First come the idle outputs, in the order
        of the packets or RESUMEs that woke them. Then come those that had just finished, in the
        order in which they finished, which is again that of the starts.
        """
        ranks: dict[tuple[int, int], int] = {}
        last: dict[int, tuple[int, int]] = {}  # The end and the rank of the latest one, by link.

        def ready(service: tuple[int, int]) -> tuple[bool, int]:
            link, start = service[1], self.starts[service]
            end, rank = last.get(link, (-1, -1))
            return (True, rank) if end == start else (False, self.first[link, start])

        by_start = sorted(self.starts, key=self.starts.__getitem__)
        for _, group in groupby(by_start, key=self.starts.__getitem__):
            for service in sorted(group, key=ready):
                ranks[service] = len(ranks)
                last[service[1]] = self.departures[service][1], ranks[service]
        return ranks

    def write(self, output: Path) -> None:
        # Every packet must have arrived, or its next output would be missing.
        assert all(row[4] >= 0 for row in self.departures.values())

        # Days also lists the packets that still wait at their host, or are being sent.
        for packet, link, far_end in self.handed:
            assert packet.uid is not None
            if packet.uid not in self.rec.packets:
                self.rec.packets[packet.uid] = self._record(packet, link, far_end)

        # Go by time, by sender, and by the starts at one adaptive switch.
        if self.net.adaptive:
            ranks = self._ranks()

            def place(uid: int, time: int, link: int) -> tuple[int, int, int]:
                return time, self.senders[link].origin.number, ranks.get((uid, link), 0)

            self.departures = dict(
                sorted(self.departures.items(), key=lambda x: place(x[0][0], x[1][1], x[0][1]))
            )
            self.arrivals.sort(key=lambda row: place(row[0], row[1], row[4]))

        self.rec.departures = [
            (row[0], row[1], row[2], row[3], row[4]) for row in self.departures.values()
        ]
        self.rec.arrivals = [(row[0], row[1], row[2], row[3], row[4]) for row in self.arrivals]
        self.rec.write(output)


def route_label(net: HashedNetwork, fid: int, key: FlowKey, seed: int, flow_seed: int) -> None:
    """Route a flow by its label, with keys that come from the seed of the flow."""
    hosts = list(net.hosts)
    a, b = hosts[key.source], hosts[key.target]
    assert isinstance(a, int) and isinstance(b, int)
    if net.router is not None:
        net.router.routes(a, b)  # On a rail fabric this message takes a source port like any other.
    keys = (
        spray_flow_key(seed, flow_seed, key.source, key.target),
        spray_flow_key(seed, flow_seed, key.target, key.source, direction=1),
    )
    net.route_by_label(fid, all_shortest_paths(net.graph, a, b), seed=seed, keys=keys)


def plb_of(table: Table) -> PLB:
    """Read a table `plb` of Swift or Falcon."""
    if unknown := table.keys() - {
        "target_delay_multiplier",
        "congestion_threshold",
        "attempt_threshold",
    }:
        raise ValueError(f"Unknown PLB option {min(unknown)!r}.")
    return PLB(
        target_multiplier=str(table.get("target_delay_multiplier", "1.01")),
        congestion_threshold=str(table.get("congestion_threshold", "0.5")),
        attempt_threshold=table.get("attempt_threshold", 5),
    )


def swift_flow(net: Network, fid: int, key: FlowKey, plb: Table | None) -> None:
    """Connect one Swift flow. With PLB it is routed by label."""
    hosts = list(net.hosts)
    a, b = hosts[key.source], hosts[key.target]
    pair = key.roce
    assert pair is not None and pair.swift is not None
    size, swift = key.termination[1], pair.swift
    env = net.hosts[a].env
    sink = SwiftSink(
        env,
        host=net.hosts[b],
        size=size,
        rx_packets=swift.rx_packets,
        rx_bytes=swift.rx_bytes,
        rx_service_rate=swift.rx_service_bps,
        ack_every_packets=pair.ack_every_packets,
        nack_interval=seconds(pair.nack_interval_ns),
        duplicate_ack=pair.duplicate_ack,
        ack_size=pair.ack_size_bytes,
    )
    SwiftRoCE(
        env,
        Flow(fid, a, b, size=size, start_time=seconds(key.start_ns)),
        host=net.hosts[a],
        mtu=key.packet_size,
        rto=seconds(pair.retransmit_timeout_ns),
        cc=swift.cc,
        sink=sink,
        priority=key.priority,
        plb=None if plb is None else plb_of(plb),
    )


def route_flow(
    net: HashedNetwork,
    fid: int,
    key: FlowKey,
    seed: int,
    spray: tuple[Table, int] | None,
) -> None:
    """Route a flow by its hosts and number on a rail fabric, by the load of the switches, or spray it.

    `spray` has the table `[routing]` and the seed of the flow.
    """
    hosts = list(net.hosts)
    a, b = hosts[key.source], hosts[key.target]
    assert isinstance(a, int) and isinstance(b, int)
    paths = all_shortest_paths(net.graph, a, b)
    if net.router is not None or len(paths) == 1:
        net.route(fid, paths[0])
        return
    if spray is None:
        net.route_adaptive(fid, paths, seed=seed)
        return
    policy, flow_seed = spray
    net.spray(
        fid,
        paths,
        mode=policy["spray"],
        seed=seed,
        flow_key=spray_flow_key(seed, flow_seed, key.source, key.target),
        entropy_count=policy["entropy_count"],
        hold=seconds(policy["hold_ns"]),
        saturated_pct=policy["saturated_pct"],
    )


def selective_pair(
    stream: Flow, src: Host, dst: Host, key: FlowKey, nscc: Table | None
) -> tuple[SelectiveRoCE, SelectiveRoCESink]:
    """Connect a selective RoCE pair with the configured congestion controller."""
    pair = key.roce
    assert pair is not None and pair.reorder_packets and stream.size is not None
    sink = SelectiveRoCESink(
        dst.env,
        host=dst,
        size=int(stream.size),
        mtu=key.packet_size,
        reorder_packets=pair.reorder_packets,
    )
    dcqcn = key.dcqcn.cc if key.dcqcn else None
    sender = SelectiveRoCE(
        src.env,
        stream,
        host=src,
        sink=sink,
        rto=seconds(pair.retransmit_timeout_ns),
        priority=key.priority,
        retry_limit=pair.retry_limit,
        cc=dcqcn if nscc is None else NSCC(**nscc),
    )
    return sender, sink


def falcon_pair(
    stream: Flow, src: Host, dst: Host, key: FlowKey, table: Table
) -> tuple[FalconRoCE, FalconSink]:
    """Connect a Falcon pair with the options of its table."""
    options = table.copy()
    plb = options.pop("plb", None)
    pair, size = key.roce, stream.size
    assert pair is not None and size is not None

    # The receiver's half of the table.
    receiver = {name: options.pop(name) for name in ("rx_packets", "rx_bytes") if name in options}
    if "rx_window_packets" in options:
        receiver["rx_window"] = options.pop("rx_window_packets")
    if "ack_timeout_ns" in options:
        receiver["ack_timeout"] = seconds(options.pop("ack_timeout_ns"))
    if "rx_service_gbps" in options:
        receiver["rx_service_rate"] = int(options.pop("rx_service_gbps") * 1_000_000_000)

    # ns.py names the windows without "_packets".
    settings = {name.removesuffix("_packets"): value for name, value in options.items()}
    sink = FalconSink(dst.env, host=dst, size=int(size), **receiver)
    sender = FalconRoCE(
        src.env,
        stream,
        host=src,
        mtu=key.packet_size,
        rto=seconds(pair.retransmit_timeout_ns),
        cc=Falcon(**settings),
        sink=sink,
        priority=key.priority,
        plb=None if plb is None else plb_of(plb),
    )
    return sender, sink


def new_pair(
    stream: Flow, src: Host, dst: Host, key: FlowKey, controls: Controls | None
) -> tuple[Any, Any]:
    """Connect a RoCE pair of any kind."""
    if controls is not None and controls[0] == "falcon":
        return falcon_pair(stream, src, dst, key, controls[1])
    if key.roce is not None and key.roce.reorder_packets:
        return selective_pair(stream, src, dst, key, None if controls is None else controls[1])
    return roce_pair(stream, src, dst, key)


def bbr_table(traffic: Table) -> Table | None:
    """Take BBR and its option out of a TCP table. The rest reads the flow as one with Reno."""
    tcp = traffic.get("tcp", {})
    if tcp.get("cc_algorithm") != "BBR":
        return None
    assert tcp["sack"]
    tcp["cc_algorithm"] = "TCPReno"
    return {"initial_rtt_ns": tcp.pop("initial_rtt_ns", None)}


def sack_pair(
    stream: Flow, src: Host, dst: Host, key: FlowKey, bbr: BBR | None = None
) -> tuple[SackTCP, SackSink]:
    """Connect a TCP pair with SACK. Days opens Reno and DCTCP with two segments, and CUBIC with one."""
    mss = key.packet_size
    cc = {
        Transport.RENO: TCPReno(mss=mss, cwnd=2 * mss),
        Transport.CUBIC: TCPCubic(mss=mss, cwnd=mss),
        Transport.DCTCP: DCTCP(mss=mss),
    }[Transport(key.transport)]
    return SackTCP(src.env, stream, bbr or cc, host=src), SackSink(dst.env, host=dst)


def attach_flow(
    net: Network,
    fid: int,
    key: FlowKey,
    sack: bool,
    controls: Controls | None,
    bbr: BBR | None = None,
) -> None:
    """Connect the two ends of a TCP flow or of a RoCE flow."""
    hosts = list(net.hosts)
    a, b = hosts[key.source], hosts[key.target]
    src, dst = net.hosts[a], net.hosts[b]
    size = key.termination[1]
    stream = Flow(fid, a, b, size=size, start_time=seconds(key.start_ns))
    if key.roce is not None:
        new_pair(stream, src, dst, key, controls)
    elif sack:
        _, dst.receivers[fid] = sack_pair(stream, src, dst, key, bbr)
    else:
        _, dst.receivers[fid] = tcp_pair(stream, src, dst, key)


def star(config: Table) -> nx.Graph:
    """Days' explicit edges: every host has a switch of its own, and `edges` join the switches."""
    hosts = config["hosts"]
    graph = nx.Graph()
    graph.add_nodes_from(hosts, type="host")
    first = len(hosts)
    graph.add_nodes_from({first + s for edge in config["edges"] for s in edge}, type="switch")
    graph.add_edges_from((h, first + h) for h in hosts)
    graph.add_edges_from((first + a, first + b) for a, b in config["edges"])
    return graph


def controller(traffic: Table) -> Controls | None:
    """Take the table of a new congestion control out of the traffic of a flow or a collective."""
    roce = traffic.get("roce", {})
    name = roce.get("congestion_control")
    if name not in ("nscc", "falcon"):
        return None
    roce["congestion_control"] = "none"
    return name, traffic.pop(name)


class HashedNetwork(Network):
    """Send the flows in `chosen` over their own paths, not over the one that a collective asks for.

    A rail fabric with ECMP routes every message by its hosts and number. With adaptive routing the
    switches choose the paths of all flows.
    """

    def __init__(self, *args: Any, seed: int, **options: Any) -> None:
        super().__init__(*args, **options)
        self.seed = seed
        self.chosen: dict[Hashable, list[int]] = {}
        self.router: rail.ECMP | None = None

    def route(
        self,
        flow_id: Hashable,
        path: Sequence[Hashable],
        reply_path: Sequence[Hashable] | None = None,
    ) -> None:
        a, b = path[0], path[-1]
        assert isinstance(a, int) and isinstance(b, int)
        if self.adaptive:
            self.route_adaptive(flow_id, all_shortest_paths(self.graph, a, b), seed=self.seed)
        elif self.router is not None:
            super().route(flow_id, *self.router.routes(a, b))
        else:
            super().route(flow_id, self.chosen.get(flow_id, path), reply_path)


def hash_stages(
    net: Network, seed: int, job: Exchange, first: int, rendezvous: Rendezvous | None
) -> None:
    """Choose the path of each flow of a collective on a fat tree by its hash.

    A clear-to-send counts as phase 6 and a chunk as phase 7, with channel 0, the connection as the
    rank and the chunk as the step. (Phase 8 is the time to empty a buffer, which has no path.)
    """
    assert isinstance(net, HashedNetwork)
    names = list(net.hosts)

    def choose(i: int, m: Message, place: tuple[int, int, int, int] | None = None) -> None:
        a, b = (names[job.spec["sources"][rank]] for rank in (m.src, m.dst))
        assert isinstance(a, int) and isinstance(b, int)
        value = stage_hash(seed, job, m, place)
        net.chosen[first + i] = fat_tree_ecmp(all_shortest_paths(net.graph, a, b), value)

    if rendezvous is None:
        for i, m in enumerate(job.messages):
            choose(i, m)
        return
    plan = Plan(job.messages, rendezvous)
    for i, (task, m) in enumerate(zip(plan.tasks, plan.messages, strict=True)):
        choose(i, m, (6 if task.kind == CTS else 7, 0, task.connection, task.chunk))


def collective(
    net: Network,
    config: Table,
    job: Exchange,
    first: int,
    table: Table | None,
    controls: Controls | None,
    sack: bool,
    computes: dict[tuple[str, int], ScheduledEvent],
) -> int:
    """Start one collective after its compute groups, with clear-to-send if it has the table.

    `first` is its first flow number. `computes` has the timers that earlier collectives have started, by
    group and host. Return how many numbers it takes more than it has messages.
    """
    env = next(iter(net.hosts.values())).env
    names = list(net.hosts)
    ranks = job.spec["sources"]
    hosts = [names[h] for h in ranks]

    def tcp(flow: Flow, src: Host, dst: Host) -> tuple[Any, Any]:
        return (sack_pair if sack else tcp_pair)(flow, src, dst, job.key)

    def roce(flow: Flow, src: Host, dst: Host) -> tuple[Any, Any]:
        return new_pair(flow, src, dst, job.key, controls)

    # The compute groups that it follows: one group with its duration for each rank.
    after = job.spec["after"]
    groups = {
        host: (group["name"], group["duration_ns"])
        for group in config["compute"]
        if group["name"] in ([after] if isinstance(after, str) else after)
        for host in group["hosts"]
    }
    options: dict[str, Any] = {"first_flow": first, "roce": roce if job.key.roce else None}
    rendezvous = None if table is None else Rendezvous(**table)
    if config.get("routing", {}).get("policy") == "FatTreeEcmp":
        hash_stages(net, config["seed"], job, first, rendezvous)
    if rendezvous is None:
        # `Collective` starts timers of its own, so no other collective may follow the same group.
        assert sum(spec["after"] == after for spec in config["collective"]) == 1
        ((_, duration),) = set(groups.values())
        Collective(net, job.messages, hosts, tcp, compute=seconds(duration), **options)
        return 0

    # As in `Collective`, each compute timer takes a packet ID after the first sends. All collectives
    # after one group share its timers.
    enter = []
    for h in ranks:
        name, duration = groups[h]
        if (name, h) not in computes:
            host = net.hosts[names[h]]
            call_at(env, 0, Host.next_packet_id, host)
            computes[name, h] = ScheduledEvent(env, duration, TIMER, host.origin.draw())
        enter.append(computes[name, h])
    options |= {"enter": enter, "finish": seconds(to_ns(config["duration"]) + 1)}
    run = RendezvousCollective(net, job.messages, hosts, tcp, rendezvous=rendezvous, **options)
    return run.plan.count - len(job.messages)


def trimming(config: Table) -> Callable[..., Network]:
    """Take the new keys out of `[switch]`, and return what makes a network with them."""
    switch = config["switch"]
    table, mark_at = switch.pop("trim", None), switch.pop("ecn_mark", "arrival")
    trim = None
    if table is not None:
        trim = Trim(
            table.pop("trimmed_capacity_bytes"),
            size=table.pop("size_bytes", 64),
            control_capacity=table.pop("control_capacity_bytes", None),
        )
        assert not table

    def network(*args: Any, ecn: ECNRamp | None, **options: Any) -> Network:
        if ecn is not None:
            ecn = ECNRamp(ecn.kmin, ecn.kmax, ecn.pmax, ecn.capacity, ecn.seed, mark_at=mark_at)
        adaptive = config.get("routing", {}).get("policy") == "Adaptive"
        return HashedNetwork(
            *args, seed=config["seed"], ecn=ecn, trim=trim, adaptive=adaptive, **options
        )

    return network


def simulate(config: Table, output: Path, flow_seeds: list[int] | None = None) -> Trace:
    """Run the scenario to its end, with one seed for each flow, by flow ID.

    Days derives the seed of a flow from all its settings. Without it, ns.py takes the flow ID.
    """
    env = simpy.Environment()

    # Take out the new tables, so that the readers of the comparison with Days see what they know.
    tables: list[Table] = []
    for flow in config.get("flow", []):
        traffic = flow["traffic"]
        controls = controller(traffic)
        swift = controls[1] if controls else traffic.get("swift", {})
        label = "plb" in swift
        tables.append(
            {
                "plb": traffic.get("swift", {}).pop("plb", None),
                "bbr": bbr_table(traffic),
                "sack": traffic.get("tcp", {}).pop("sack", False),
                "controls": controls,
                "label": label,
            }
        )

    # Days numbers the flows in the order of their settings. The new tables do not take part, so
    # no scenario may have two flows that differ only there.
    keys = [flow_key(flow) for flow in config.get("flow", [])]
    order = sorted(range(len(keys)), key=lambda i: keys[i])
    flows = [keys[i] for i in order]
    assert len(set(flows)) == len(flows)

    # The messages of a collective are flows after the others.
    collectives = config.get("collective", [])
    rendezvous = [spec.pop("rendezvous", None) for spec in collectives]
    controls = [controller(spec["traffic"]) for spec in collectives]
    sacks = [spec["traffic"].get("tcp", {}).pop("sack", False) for spec in collectives]
    jobs = exchanges(config, flows)

    policy = config.get("routing", {}).get("policy")
    net = build(
        env,
        config,
        flows,
        network_type=cast(type[Network], trimming(config)),
        graph=star(config) if "edges" in config else None,
    )
    trace = Trace(net, env)
    assert isinstance(net, HashedNetwork)
    if "spectrum_x" in config.get("topology", {}) and policy not in ("Adaptive", "Spray"):
        net.router = rail.ECMP(net.graph)
    for fid, i in enumerate(order):
        key, table = flows[fid], tables[i]
        flow_seed = fid if flow_seeds is None else flow_seeds[fid]
        if table["label"]:
            route_label(net, fid, key, config["seed"], flow_seed)
        else:
            spray = (config["routing"], flow_seed) if policy == "Spray" else None
            route_flow(net, fid, key, config["seed"], spray)
        if key.roce is not None and key.roce.swift is not None:
            swift_flow(net, fid, key, table["plb"])
        else:
            bbr = None
            if table["bbr"] is not None:
                rtt = table["bbr"]["initial_rtt_ns"]
                bbr = BBR(
                    mss=key.packet_size,
                    initial_rtt=None if rtt is None else seconds(rtt),
                    seed=config["seed"],
                    key=spray_flow_key(config["seed"], flow_seed, key.source, key.target),
                )
            attach_flow(net, fid, key, table["sack"], table["controls"], bbr)

    more = 0
    computes: dict[tuple[str, int], ScheduledEvent] = {}
    for job, table, control, sack in zip(jobs, rendezvous, controls, sacks, strict=True):
        more += collective(net, config, job, job.first + more, table, control, sack, computes)

    env.run(until=seconds(to_ns(config["duration"]) + 1))
    trace.write(output)
    return trace


def load(name: str) -> Table:
    text = (FOLDER / f"{name}.toml").read_text(encoding="utf-8")
    return tomllib.loads(text, parse_float=Decimal)


def flow_seeds(name: str) -> list[int] | None:
    """Read the seeds of the flows from `<name>.json`, if there is one."""
    path = FOLDER / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def main() -> None:
    for name in NAMES:
        trace = simulate(load(name), FOLDER / name, flow_seeds(name))
        dropped = sum(row[2] == "dropped" for row in trace.arrivals)
        print(f"{name}: {len(trace.rec.packets)} packets, {dropped} dropped")


if __name__ == "__main__":
    main()
