"""Run one scenario file through ns.py and write its packet records.

The files are Days scenarios in TOML, so that both simulators can read the same input. They cover
protocols that Days does not have yet, or not in the revision of tests/reference/days, so the
records beside them come from ns.py alone. Write them again with

    uv run --locked python -m tests.reference.scenarios.replay

and review the difference before committing it.
"""

import json
import tomllib
from collections.abc import Hashable
from decimal import Decimal
from pathlib import Path
from typing import Any

import simpy

from ns.demux.fib_demux import SprayPorts
from ns.demux.flow_label import LabelPorts
from ns.flow.cc import TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.flow.plb import PLB
from ns.packet.packet import Packet
from ns.packet.roce_sink import SwiftSink
from ns.packet.swift import SwiftRoCE
from ns.packet.tcp_sack import SackSink, SackTCP
from ns.topos import rail
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, spray_flow_key
from ns.utils.recorder import Recorder, Tap, _Record
from ns.utils.schedule import seconds, to_ns
from scripts.compare_days import Flow as FlowKey
from scripts.compare_days import Table, Transport, flow_key
from tests.exact.random_rail import build, tcp_pair

FOLDER = Path(__file__).parent
NAMES = sorted(path.stem for path in FOLDER.glob("*.toml"))


class Trace:
    """Record every packet on every link of a network, whatever chooses its route.

    A fixed route or a flow label gives the whole route when the packet leaves its host. A switch
    that chooses by its queues decides only on arrival, so there the route grows link by link.
    """

    def __init__(self, net: Network, env: simpy.Environment, tcp: set[int]) -> None:
        self.net, self.env, self.tcp = net, env, tcp
        self.rec = Recorder(env)

        # Rows as lists, because the output that takes a packet is known only after its arrival.
        self.departures: dict[tuple[int, int], list[int]] = {}
        self.arrivals: list[list[Any]] = []

        # The devices behind each link, for walking the forwarding tables.
        for (u, v), device in net.ports.items():
            link = device.origin.number
            wire = net.wires[u, v]
            device.out = self._departure(wire, link)
            wire.out = self._arrival(wire.out, link, v)
        for u, switch in net.switches.items():
            links = [net.ports[u, v].origin.number for v in self._neighbors(u)]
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
                break
            assert isinstance(port, int)
            following = self._neighbors(node)[port]
            route.append(net.ports[node, following].origin.number)
            node = following
        return route

    def _departure(self, wire: Any, link: int) -> Tap:
        source_is_host = link < len(self.net.hosts)
        far_end = next(v for (u, v), d in self.net.ports.items() if d.origin.number == link)

        def put(packet: Packet) -> Any:
            assert packet.uid is not None
            if source_is_host:
                kind = packet.kind
                if packet.flow_id in self.tcp:
                    kind = "tcp_data" if packet.ack is None else "tcp_ack"
                record = _Record(packet.flow_id, int(packet.size), kind)
                record.route = self._route(packet, link, far_end)
                assert packet.uid not in self.rec.packets
                self.rec.packets[packet.uid] = record
            row = [packet.uid, to_ns(self.env.now), link, link, -1]
            self.departures[packet.uid, link] = row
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
                row[3] = self.departures[packet.uid, link][4] = host.origin.number
            result = out.put(packet)
            if host is None and result is None:
                row[2] = "dropped"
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
            row[3] = self.departures[packet.uid, row[4]][4] = link
            if len(record.route) == record.hop:
                record.route.append(link)
            assert record.route[record.hop] == link
            return out.put(packet)

        return put

    def write(self, output: Path) -> None:
        # Every packet must have arrived, or its next output would be missing.
        assert all(row[4] >= 0 for row in self.departures.values())
        self.rec.departures = [
            (row[0], row[1], row[2], row[3], row[4]) for row in self.departures.values()
        ]
        self.rec.arrivals = [(row[0], row[1], row[2], row[3], row[4]) for row in self.arrivals]
        self.rec.write(output)


def swift_flow(net: Network, fid: int, key: FlowKey, plb: Table, seed: int, flow_seed: int) -> None:
    """Connect one Swift flow with PLB, routed by label."""
    hosts = list(net.hosts)
    a, b = hosts[key.source], hosts[key.target]
    assert isinstance(a, int) and isinstance(b, int)
    keys = (
        spray_flow_key(seed, flow_seed, key.source, key.target),
        spray_flow_key(seed, flow_seed, key.target, key.source, direction=1),
    )
    net.route_by_label(fid, all_shortest_paths(net.graph, a, b), seed=seed, keys=keys)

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
    if unknown := plb.keys() - {
        "target_delay_multiplier",
        "congestion_threshold",
        "attempt_threshold",
    }:
        raise ValueError(f"Unknown PLB option {min(unknown)!r}.")
    SwiftRoCE(
        env,
        Flow(fid, a, b, size=size, start_time=seconds(key.start_ns)),
        host=net.hosts[a],
        mtu=key.packet_size,
        rto=seconds(pair.retransmit_timeout_ns),
        cc=swift.cc,
        sink=sink,
        priority=key.priority,
        plb=PLB(
            target_multiplier=str(plb.get("target_delay_multiplier", "1.01")),
            congestion_threshold=str(plb.get("congestion_threshold", "0.5")),
            attempt_threshold=plb.get("attempt_threshold", 5),
        ),
    )


def tcp_flow(net: Network, router: rail.ECMP, fid: int, key: FlowKey, sack: bool) -> None:
    """Connect one TCP flow of a rail fabric, whose route depends only on its hosts and number."""
    net.route(fid, *router.routes(key.source, key.target))
    src, dst = net.hosts[key.source], net.hosts[key.target]
    stream = Flow(
        fid, key.source, key.target, size=key.termination[1], start_time=seconds(key.start_ns)
    )
    if sack:
        # Days opens Reno and DCTCP with two segments, and CUBIC with one.
        mss = key.packet_size
        cc = {
            Transport.RENO: TCPReno(mss=mss, cwnd=2 * mss),
            Transport.CUBIC: TCPCubic(mss=mss, cwnd=mss),
            Transport.DCTCP: DCTCP(mss=mss),
        }[Transport(key.transport)]
        SackTCP(src.env, stream, cc, host=src)
        dst.receivers[fid] = SackSink(dst.env, host=dst)
    else:
        _, dst.receivers[fid] = tcp_pair(stream, src, dst, key)


def simulate(config: Table, output: Path, flow_seeds: list[int] | None = None) -> Trace:
    """Run the scenario to its end. `flow_seeds` stand for the flows in the hashes.

    Days derives this number from all settings of a flow. Without it, ns.py takes the flow ID.
    """
    env = simpy.Environment()

    # Take out the new tables, so that the readers of the comparison with Days see what they know.
    tables: list[Table] = []
    for flow in config["flow"]:
        traffic = flow["traffic"]
        tables.append(
            {
                "plb": traffic.get("swift", {}).pop("plb", None),
                "sack": traffic.get("tcp", {}).pop("sack", False),
            }
        )

    # Days numbers the flows in the order of their settings. The new tables do not take part, so
    # no scenario may have two flows that differ only there.
    keys = [flow_key(flow) for flow in config["flow"]]
    order = sorted(range(len(keys)), key=lambda i: keys[i])
    flows = [keys[i] for i in order]
    assert len(set(flows)) == len(flows)

    net = build(env, config, flows)
    trace = Trace(net, env, {fid for fid, key in enumerate(flows) if 1 <= key.transport <= 3})
    router = rail.ECMP(net.graph) if "spectrum_x" in config["topology"] else None
    for fid, i in enumerate(order):
        key, table = flows[fid], tables[i]
        if fid in trace.tcp:
            assert router is not None
            tcp_flow(net, router, fid, key, table["sack"])
        else:
            flow_seed = fid if flow_seeds is None else flow_seeds[fid]
            assert table["plb"] is not None
            swift_flow(net, fid, key, table["plb"], config["seed"], flow_seed)

    env.run(until=seconds(to_ns(config["duration"]) + 1))
    trace.write(output)
    return trace


def load(name: str) -> Table:
    text = (FOLDER / f"{name}.toml").read_text(encoding="utf-8")
    return tomllib.loads(text, parse_float=Decimal)


def flow_seeds(name: str) -> list[int] | None:
    """Read the numbers of the flows from `<name>.json`, if there is one."""
    path = FOLDER / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def main() -> None:
    for name in NAMES:
        trace = simulate(load(name), FOLDER / name, flow_seeds(name))
        dropped = sum(row[2] == "dropped" for row in trace.arrivals)
        print(f"{name}: {len(trace.rec.packets)} packets, {dropped} dropped")


if __name__ == "__main__":
    main()
