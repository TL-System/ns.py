"""Wire ordinary ns.py hosts, switches and links from a NetworkX graph."""

from collections.abc import Hashable, Sequence
from itertools import pairwise
from math import isfinite
from typing import Any, cast

import networkx as nx
import simpy

from ns.host.host import Host
from ns.packet.packet import Packet
from ns.port.port import Port
from ns.port.wire import Wire
from ns.scheduler.base import Classifier, Scheduler, by_flow
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
from ns.switch.switch import FairPacketSwitch, SimplePacketSwitch
from ns.utils.schedule import Origin, to_ns

type Link = tuple[Hashable, Hashable]


def _label(node: Hashable) -> tuple[bool, int | str]:
    return (False, node) if isinstance(node, int) else (True, str(node))


class _NoRoute:
    """The default output of each switch: a lost flow is a mistake in the script."""

    def put(self, packet: Packet) -> None:
        raise ValueError(
            f"No route for flow {packet.flow_id!r}. Call net.route(flow_id, path), "
            "and give TCP and RoCE endpoints host=net.hosts[node]."
        )


class _Wires(dict[Link, Wire]):
    """Split a plain FIFO link into port and Wire when a script asks for the wire."""

    def __init__(self) -> None:
        self.folded: dict[Link, tuple[Port, Any]] = {}

    def add(self, link: Link, tx: Any, delay: float, node: Any) -> Wire:
        origin = tx.origin
        wire = Wire(tx.env, lambda: delay, wire_id=origin.number, origin=origin)
        wire.out = node
        self[link] = wire
        return wire

    def __missing__(self, link: Link) -> Wire:
        port, node = self.folded[link]
        if port.packets_received:
            raise ValueError(f"Get net.wires[{link}] before the first packet.")
        wire = self.add(link, port, port.delay, node)
        port.delay = 0
        if port.out is node:  # Otherwise a later stage already follows the port.
            port.out = wire
        return wire


class Network:
    """Connect each edge in both directions. Nodes have type host or switch.

    Edge rate (bits/s) and delay (seconds) override the defaults. buffer_size
    counts resident packets per switch output. waiting_limit counts waiting
    packets, unless ECN supplies a byte limit. For a fair switch give server,
    weights and optionally flow_classes as in FairPacketSwitch.
    Set telemetry=True for HPCC stamps on every switch output.

    Send via hosts[src].tx and register receivers on hosts[dst]. Give TCP and
    RoCE endpoints host=hosts[node]. Each ports[u, v] is the transmitting host
    or switch port of a link. A plain FIFO port includes the link's delay, which
    saves an event per packet. Get wires[u, v] before the first packet to have a
    separate Wire on any link, for a tap or another stage. PAUSE frames and
    credits take the reverse_delay of pfc or credit, so set it to the link delay.
    """

    def __init__(
        self,
        env: simpy.Environment,
        graph: nx.Graph,
        rate: float,
        delay: float = 0,
        buffer_size: int | None = None,
        *,
        server: str = "FIFO",
        weights: list | dict | None = None,
        flow_classes: Classifier = by_flow,
        waiting_limit: int = 0,
        ecn: ECNRamp | None = None,
        pfc: PFC | None = None,
        credit: Credit | None = None,
        telemetry: bool = False,
    ) -> None:
        if graph.is_directed() or graph.is_multigraph() or any(nx.selfloop_edges(graph)):
            raise ValueError("Use a simple undirected graph without self-loops.")
        if waiting_limit < 0 or (buffer_size is not None and buffer_size < 0):
            raise ValueError("Packet limits must be nonnegative.")

        hosts, switches = [], []
        for node, kind in graph.nodes(data="type"):
            if kind == "host":
                if len(graph[node]) != 1:
                    raise ValueError(f"Host {node!r} needs exactly one link.")
                hosts.append(node)
            elif kind == "switch":
                switches.append(node)
            else:
                raise ValueError(f"Node {node!r} needs type 'host' or 'switch'.")

        # Days numbers fat-tree and Dragonfly hosts by slot across switches.
        # Ports follow (switch, neighbor), with host neighbors first.
        layer = nx.get_node_attributes(graph, "layer")
        tiers = {"edge": 0, "aggregation": 1, "core": 2}
        switches.sort(key=lambda s: (tiers.get(layer.get(s), 0), _label(s)))
        slots = {}
        for s in switches:
            if layer.get(s) in ("edge", "router"):
                rack = [v for v in graph[s] if graph.nodes[v]["type"] == "host"]
                slots.update({h: i for i, h in enumerate(sorted(rack, key=_label))})
        hosts.sort(key=lambda h: (slots.get(h, 0), _label(h)))
        order = {node: i for i, node in enumerate(hosts + switches)}

        self.hosts: dict[Hashable, Host] = {}
        self.switches: dict[Hashable, SimplePacketSwitch | FairPacketSwitch] = {}
        self.ports: dict[Link, Host | Port | Scheduler] = {}
        self.port_numbers: dict[Link, int] = {}
        self.wires = _Wires()
        self.telemetry = telemetry
        self._routed: set[Hashable] = set()

        process_count = 2 * graph.number_of_edges()
        for u in hosts:
            (v,) = graph[u]
            host = Host(
                env,
                graph[u][v].get("rate", rate),
                origin=Origin(order[u]),
                process_count=process_count,
                pfc=pfc,
                credit=credit if graph.nodes[v]["type"] == "switch" else None,
            )
            self.hosts[u] = self.ports[u, v] = host

        for u in switches:
            neighbors = sorted(graph[u], key=order.__getitem__)
            # Only transmissions into a switch spend credits.
            pools = None
            if credit is not None:
                pools = [None if v in self.hosts else credit for v in neighbors]
            if server == "FIFO":
                switch = SimplePacketSwitch(
                    env,
                    len(neighbors),
                    rate,
                    buffer_size,
                    element_id=str(u),
                    flow_classes=flow_classes,
                    ecn=ecn,
                    pfc=pfc,
                    credit=pools,
                    telemetry=telemetry,
                )
            else:
                switch = FairPacketSwitch(
                    env,
                    len(neighbors),
                    rate,
                    buffer_size,
                    weights or [],
                    server,
                    flow_classes,
                    element_id=str(u),
                    ecn=ecn,
                    pfc=pfc,
                    credit=pools,
                    telemetry=telemetry,
                )
            switch.demux.default = _NoRoute()
            self.switches[u] = switch
            for i, v in enumerate(neighbors):
                port = switch.ports[i]
                port.rate = graph[u][v].get("rate", rate)
                port.origin = switch.egress_ports[i].origin = Origin(len(self.ports))
                port.waiting_limit = waiting_limit if ecn is None else 0
                self.ports[u, v] = port
                self.port_numbers[u, v] = i

        for (u, v), tx in self.ports.items():
            latency = graph[u][v].get("delay", delay)
            if not isfinite(tx.rate) or tx.rate <= 0:
                raise ValueError(f"Link {u!r} to {v!r} needs a positive finite rate.")
            if not isfinite(latency) or latency < 0:
                raise ValueError(f"Link {u!r} to {v!r} needs a finite delay >= 0.")
            node = self.hosts[v] if v in self.hosts else self.switches[v]
            if isinstance(tx, Port) and to_ns(latency):
                tx.delay, tx.out = latency, node
                self.wires.folded[u, v] = tx, node
            else:
                tx.out = self.wires.add((u, v), tx, latency, node)

    def route(self, flow_id: Hashable, path: Sequence[Hashable]) -> None:
        """Install one host-to-host path and the reverse route for its replies."""
        if flow_id in self._routed:
            raise ValueError(f"Flow {flow_id!r} is already routed.")
        for node in path:
            if node not in self.hosts and node not in self.switches:
                raise ValueError(f"Unknown node {node!r}.")
        if len(path) < 2 or path[0] not in self.hosts or path[-1] not in self.hosts:
            raise ValueError("A path must start and end at distinct hosts.")
        if len(set(path)) != len(path):
            raise ValueError("A path cannot repeat a node.")
        for u, v in pairwise(path):
            if (u, v) not in self.ports:
                raise ValueError(f"No link from {u!r} to {v!r}.")

        for previous, u, v in zip(path, path[1:], path[2:]):
            demux = self.switches[u].demux
            fib = cast(dict[Hashable, int], demux.fib)
            fib[flow_id] = self.port_numbers[u, v]
            demux.feedback[flow_id] = self.port_numbers[u, previous]
        if self.telemetry:
            self.hosts[path[0]].switch_hops[flow_id] = len(path) - 2
        self._routed.add(flow_id)
