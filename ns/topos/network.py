"""Wire ordinary ns.py hosts, switches and links from a NetworkX graph.

A NetworkX graph only says who is connected to whom. `Network` turns it into
running objects: a `Host` or a packet switch for every node, and for both
directions of every edge a sending port and the link behind it. A script then
tells the network which way each flow goes (`route` or `spray`), attaches
traffic sources and sinks to the hosts, and runs the SimPy environment.

A flow is a stream of packets with the same `flow_id`. A packet travels as
follows, where each arrow is `out.put(packet)`:

    hosts[a].tx --> link --> a switch: demux --> output port --> link --> hosts[b]

The demux (demultiplexer) of a switch looks the flow up in the switch's
forwarding table and picks the output port.
"""

from collections import defaultdict
from collections.abc import Hashable, Mapping, Sequence
from itertools import pairwise
from math import isfinite
from typing import Any, cast

import networkx as nx
import simpy

from ns.demux.fib_demux import SprayPorts
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.port.port import Port
from ns.port.wire import Wire
from ns.scheduler.base import Classifier, Scheduler, by_flow
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
from ns.switch.switch import FairPacketSwitch, SimplePacketSwitch
from ns.topos.order import sort_nodes
from ns.topos.routing import spray_indices
from ns.utils.schedule import Origin, to_ns

# One direction of an edge, as (sending node, receiving node).
type Link = tuple[Hashable, Hashable]


class _NoRoute:
    """The default output of each switch: a lost flow is a mistake in the script."""

    def put(self, packet: Packet) -> None:
        # A demux would otherwise drop the packet and only count it, and the
        # script would end with an empty sink and no hint why.
        raise ValueError(
            f"No route for flow {packet.flow_id!r}. Call net.route(flow_id, path), "
            "and give TCP and RoCE endpoints host=net.hosts[node]."
        )


class _Wires(dict[Link, Wire]):
    """Split a link into sender and Wire when a script asks for the wire.

    A `Host` and a plain FIFO `Port` can add the propagation delay of their link
    by themselves, so that one event per packet covers both sending and
    propagation. Such a link is "folded": it has no `Wire` object. Looking it up
    as `wires[u, v]` creates the wire on demand and moves the delay into it.

    Only the lookup with square brackets does that. `in`, `get`, `len` and
    iteration see just the wires that already exist.
    """

    def __init__(self) -> None:
        # The folded links: their sender and the node at the far end.
        self.folded: dict[Link, tuple[Port | Host, Any]] = {}

    def add(self, link: Link, tx: Any, delay: float, node: Any) -> Wire:
        """Create the wire of `link` behind the sender `tx`, ending at `node`."""

        # The wire shares the sender's origin, so its arrivals are ordered among
        # other events of the same nanosecond by the number of this link.
        origin = tx.origin
        wire = Wire(tx.env, lambda: delay, wire_id=origin.number, origin=origin)

        wire.out = node
        self[link] = wire
        return wire

    def __missing__(self, link: Link) -> Wire:
        """Unfold a link. Python calls this when `self[link]` finds no wire."""

        # An unknown link raises KeyError here, as in any dictionary.
        tx, node = self.folded[link]

        # Earlier packets have their arrival scheduled with the delay included,
        # so it is too late to move the delay into a wire.
        if tx.packets_sent if isinstance(tx, Host) else tx.packets_received:
            raise ValueError(f"Get net.wires[{link}] before the first packet.")

        # The delay moves to the wire, so that it is not counted twice.
        wire = self.add(link, tx, tx.delay, node)
        tx.delay = 0

        # Put the wire between sender and node. If the script has already placed
        # its own stage behind the sender, it connects that stage to the wire.
        if tx.out is node:
            tx.out = wire
        return wire


class Network:
    """Connect each edge in both directions. Nodes have type host or switch.

    The graph
    ---------
    It must be a simple undirected `networkx.Graph`: one edge at most between
    two nodes, and no edge from a node to itself. Node names are any hashable
    values, such as 7 or "server". Every node needs the attribute `type`, which
    is "host" or "switch", and every host needs exactly one edge. An edge may
    carry `rate` (bits/s) and `delay` (seconds), which override the defaults of
    this class in both directions. The builders in `ns.topos` make such graphs;
    their `layer` node attribute also affects the port numbering below.

    What is made
    ------------
    - For each host node a `Host`, in `hosts[node]`. It is a network card that
      all flows of the host share. Its transmit queue has no limit.
    - For each switch node a packet switch, in `switches[node]`, with one output
      per neighbor. It is a `SimplePacketSwitch` if `server` is "FIFO", and a
      `FairPacketSwitch` otherwise.
    - For each direction of an edge a sender, in `ports[u, v]`, which puts the
      packets of `u` onto the link to `v`. From a host this is the `Host`
      itself. From a switch it is a `Port` (a plain FIFO) or a scheduler such as
      a `DRRServer`. A FIFO switch with `ecn`, `pfc`, `credit` or `telemetry`
      uses a `FIFOServer`, which is a scheduler too.
    - For each direction also the link itself, a `Wire`, in `wires[u, v]`. A
      host or a plain FIFO port includes the link's delay instead, which saves an
      event per packet. Such a wire is made only when a script asks for it.

    Port numbers and ties
    ---------------------
    The outputs of switch `u` are numbered from 0, and `port_numbers[u, v]` is
    the one toward `v`: an index into `switches[u].ports` and `.egress_ports`.
    Host neighbors come first, then switch neighbors, each group in the order of
    the nodes described next.

    Every sender also has a number of its own, `ports[u, v].origin.number`,
    unique in the network. Hosts come first, then the switch outputs, switch by
    switch. When several events fall into the same nanosecond, the lower number
    goes first. So the numbers decide, for example, which of two packets that
    arrive together gets the last place in a full queue. The numbers follow from
    the node names, layers and edges, not from the order in which the script
    added them. The rule is that of Days, a simulator written in Rust:

    - Switches: those with `layer` "aggregation" come after the others, and
      "core" switches last. Within a layer they go by name (integers by value,
      then other names as text).
    - Hosts: by their slot on their switch, then by name. The slot counts the
      hosts of one switch in name order, starting at 0, so all first hosts come
      before all second hosts. Only switches with `layer` "edge" or "router"
      give slots, as in a fat tree or a Dragonfly. Elsewhere hosts simply go by
      name.

    Traffic
    -------
    Call `route(flow_id, path)` for a fixed path or `spray(flow_id, paths)` to
    spread packets over several paths. Replies have one fixed path in either
    case. Send via `hosts[src].tx` (make it the `out` of a source) and
    register receivers on the destination, as
    `hosts[dst].receivers[flow_id]`. Give TCP and RoCE endpoints `host=hosts[node]`.

    Measuring
    ---------
    - `switches[u].egress_ports[port_numbers[u, v]]` is the buffer of the output
      toward `v`, for every kind of switch: `packet_count` and `byte_size` say
      what it holds, `packets_received` and `packets_dropped` what came in and
      what was lost.
    - `ports[u, v]` is the sender itself. A scheduler there also tells how many
      packets are still waiting, with `total_packets()`. Change `rate`, or a
      scheduler's `flow_classes`, to change just that one.
    - `switches[u].demux.packets_received` counts what reached the switch.
    - A sink's `perhop_times` records when a packet arrived at each switch
      output, under the name "{node}_{port number}".

    To put a tap or another stage between a sender and its link, get the `Wire`
    and connect `ports[u, v].out = tap` and `tap.out = wires[u, v]`. Get the
    wire of a host or a plain FIFO port before the first packet.

    Options
    -------
    Each switch option applies to every switch output of the network.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment.
    graph: networkx.Graph
        the topology, as described above.
    rate: float
        rate of every link in bits/s, unless its edge has `rate`. It must be
        positive and finite.
    delay: float
        propagation delay of every link in seconds, unless its edge has `delay`.
        Defaults to 0.
    buffer_size: int or None
        packets that may be resident in one switch output, including the one
        being sent. Zero admits nothing. Defaults to None, which is unlimited.
    server: str
        how switches pick the next packet: "FIFO", "SP", "DRR", "WRR", "WFQ" or
        "VirtualClock". Defaults to "FIFO".
    weights: list, dict or None
        one value per scheduling class, as in `FairPacketSwitch`: weights for
        DRR, WRR and WFQ, priorities for SP, seconds per bit for VirtualClock.
        A list is indexed by class number. Required unless `server` is "FIFO",
        which ignores it. Defaults to None.
    flow_classes: callable
        returns the scheduling class of a packet. Defaults to its flow ID, so
        `weights` then needs an entry for every flow. With `pfc`, a function of
        your own also needs `PFC(priority=...)`. A plain FIFO port ignores it.
    waiting_limit: int
        limit in packets on those waiting in one switch output, not counting the
        one being sent. Defaults to 0, which is unlimited. With `ecn` its byte
        limit applies instead.
    ecn: ECNRamp or None
        marks data packets that find a long queue at a switch output (explicit
        congestion notification). Defaults to None.
    pfc: PFC or None
        priority flow control: a switch output with a long queue tells the
        sender before it to pause. Hosts are paused only with
        `PFC(host_links=True)`. A PAUSE frame needs the time to send 64 bytes
        plus the `reverse_delay` of this object to get back. The delay of the
        link does not enter, so set `reverse_delay` to it, or to a function of
        the sender if the links differ. Defaults to None.
    credit: Credit or None
        credit flow control on every link into a switch: the sender sends only
        what the receiver has room for. Returned credits likewise take the
        `reverse_delay` of this object, so set it to the link delay. Not
        together with `pfc`. Defaults to None.
    telemetry: bool
        whether every switch output stamps HPCC data packets with its queue and
        link state (HPCC is a congestion control that reads these stamps).
        Defaults to False.

    Example
    -------
    Host "a" sends three packets of 1000 bytes, 1 µs apart, to host "b". Each
    takes 1 µs to send on the first link and 8 µs on the slower second one, so
    they queue in the switch and each waits longer than the one before:

        import networkx as nx
        import simpy

        from ns.packet.dist_generator import DistPacketGenerator
        from ns.packet.sink import PacketSink
        from ns.topos.network import Network

        env = simpy.Environment()
        graph = nx.Graph()
        graph.add_nodes_from(["a", "b"], type="host")
        graph.add_node("s", type="switch")
        graph.add_edge("a", "s")
        graph.add_edge("s", "b", rate=1e9)

        net = Network(env, graph, rate=8e9, delay=1e-6)
        net.route(0, ["a", "s", "b"])
        sink = net.hosts["b"].receivers[0] = PacketSink(env)
        source = DistPacketGenerator(env, "g", lambda: 1e-6, lambda: 1000, size=3000)
        source.out = net.hosts["a"].tx
        env.run()

        queue = net.switches["s"].egress_ports[net.port_numbers["s", "b"]]
        print([round(wait * 1e6) for wait in sink.waits[0]], queue.packets_received)
        # [11, 18, 25] 3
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
        # Refuse input that would otherwise fail later with a puzzling message.
        if graph.is_directed() or graph.is_multigraph() or any(nx.selfloop_edges(graph)):
            raise ValueError("Use a simple undirected graph without self-loops.")
        if waiting_limit < 0 or (buffer_size is not None and buffer_size < 0):
            raise ValueError("Packet limits must be nonnegative.")

        for node, kind in graph.nodes(data="type"):
            if kind not in ("host", "switch"):
                raise ValueError(f"Node {node!r} needs type 'host' or 'switch'.")

            # A host has one network card, so it needs no forwarding table.
            if kind == "host" and len(graph[node]) != 1:
                raise ValueError(f"Host {node!r} needs exactly one link.")

        # The order of the nodes fixes every number below, and thereby who goes
        # first among events of the same nanosecond (see the class docstring).
        # One ranking of all nodes, hosts first. Ports follow (switch, neighbor).
        hosts, switches = sort_nodes(graph)
        order = {node: i for i, node in enumerate(hosts + switches)}

        # The graph itself, for its node attributes. NVLink reads `server` there.
        self.graph = graph

        # The devices, by node name.
        self.hosts: dict[Hashable, Host] = {}
        self.switches: dict[Hashable, SimplePacketSwitch | FairPacketSwitch] = {}

        # What sends in each direction of a link, by (sending node, receiving node).
        self.ports: dict[Link, Host | Port | Scheduler] = {}

        # The index of a switch output within its switch. Hosts have no entry.
        self.port_numbers: dict[Link, int] = {}

        # The link behind each sender, with the same key.
        self.wires = _Wires()

        # Whether switches stamp packets, and the flows that have a route.
        self.telemetry = telemetry
        self._routed: set[Hashable] = set()

        # Every attempt to send a packet gets a unique ID. Each host takes every
        # `process_count`-th number, starting at its own origin number, where
        # the count is that of all senders: two for each edge.
        process_count = 2 * graph.number_of_edges()

        # Create the hosts first. They are entered into `ports` in order, so host
        # number i has origin number i.
        for u in hosts:
            # The one neighbor of this host.
            (v,) = graph[u]

            host = Host(
                env,
                graph[u][v].get("rate", rate),
                origin=Origin(order[u]),
                process_count=process_count,
                pfc=pfc,
                # A host spends credits only if its link leads into a switch.
                credit=credit if graph.nodes[v]["type"] == "switch" else None,
            )

            # The host is also the sender of its link.
            self.hosts[u] = self.ports[u, v] = host

        # Then the switches, each with one output per neighbor.
        for u in switches:
            # Output i leads to neighbors[i]. Hosts come first, as they rank lower.
            neighbors = sorted(graph[u], key=order.__getitem__)

            # Only transmissions into a switch spend credits.
            pools = None
            if credit is not None:
                pools = [None if v in self.hosts else credit for v in neighbors]

            # A FIFO switch can use plain ports. The other disciplines need a
            # scheduler at each output.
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

            # Complain about a packet whose flow has no route, rather than drop it.
            switch.demux.default = _NoRoute()
            self.switches[u] = switch

            # Adjust each output to its link.
            for i, v in enumerate(neighbors):
                port = switch.ports[i]
                port.rate = graph[u][v].get("rate", rate)

                # The next free number in the network. The buffer in front of a
                # scheduler gets the same one (for a plain port they are one object).
                port.origin = switch.egress_ports[i].origin = Origin(len(self.ports))

                # An ECN ramp limits the queue in bytes, which replaces the limit
                # in packets.
                port.waiting_limit = waiting_limit if ecn is None else 0

                self.ports[u, v] = port
                self.port_numbers[u, v] = i

        # Every node exists now, so each sender can be connected to the far end.
        for (u, v), tx in self.ports.items():
            latency = graph[u][v].get("delay", delay)

            # Check the values that are actually used, from the edge or the default.
            if not isfinite(tx.rate) or tx.rate <= 0:
                raise ValueError(f"Link {u!r} to {v!r} needs a positive finite rate.")
            if not isfinite(latency) or latency < 0:
                raise ValueError(f"Link {u!r} to {v!r} needs a finite delay >= 0.")

            node = self.hosts[v] if v in self.hosts else self.switches[v]

            # A host and a plain FIFO port can carry a delay themselves. A scheduler,
            # or a link whose delay rounds to zero nanoseconds, gets a wire.
            if isinstance(tx, (Host, Port)) and to_ns(latency):
                tx.delay, tx.out = latency, node
                self.wires.folded[u, v] = tx, node
            else:
                tx.out = self.wires.add((u, v), tx, latency, node)

    def _check_path(self, path: Sequence[Hashable]) -> None:
        """Check a route in either direction before installing it on any switch."""

        # Name a missing node before looking for its links.
        for node in path:
            if node not in self.hosts and node not in self.switches:
                raise ValueError(f"Unknown node {node!r}.")

        # Visiting a switch twice would require two next hops for the same flow.
        if len(path) < 2 or path[0] not in self.hosts or path[-1] not in self.hosts:
            raise ValueError("A path must start and end at distinct hosts.")
        if len(set(path)) != len(path):
            raise ValueError("A path cannot repeat a node.")

        for u, v in pairwise(path):
            if (u, v) not in self.ports:
                raise ValueError(f"No link from {u!r} to {v!r}.")

    def route(
        self,
        flow_id: Hashable,
        path: Sequence[Hashable],
        reply_path: Sequence[Hashable] | None = None,
    ) -> None:
        """Install a flow's data path and the path for its replies.

        `path` lists node names from the sending host to the receiving host, such
        as `["a", "s", "b"]`. `ns.topos.routing.shortest_path` returns one.
        Replies retrace it by default. An explicit `reply_path` runs from the
        receiving host back to the sender and may cross different switches.
        For rail ECMP, use `net.route(flow_id, *router.routes(src, dst))`.

        A reply is a packet with an acknowledgment number (TCP or RoCE ACKs and
        NACKs) or a RoCE control packet, such as a congestion notification (CNP).
        It carries the same flow ID as the data. PAUSE frames and link credits are
        not replies: on either path they go back one link, to the previous
        transmitter. HPCC ACKs return the data path's stamps and collect no new ones.

        This only fills forwarding tables. Attaching the source and the sink to
        the two hosts is up to the script. A flow can be routed once. Call this
        before creating an HPCC sender, which needs the number of switches.
        """

        # Skip the first link, since a host has only one way out.
        self._check_path(path)
        outputs = {u: self.port_numbers[u, v] for u, v in pairwise(path[1:])}
        self._install(flow_id, outputs, path, reply_path)

    def spray(
        self,
        flow_id: Hashable,
        paths: Sequence[Sequence[Hashable]],
        *,
        mode: str = "permute",
        seed: int = 0,
        flow_key: int | None = None,
        reply_path: Sequence[Hashable] | None = None,
    ) -> None:
        """Choose a path for every data packet, including each retransmission.

        Give equal-length paths between the same hosts, in the order returned
        by `ns.topos.routing.all_shortest_paths`. "permute" (the default)
        visits each path once per round. "random" draws independently for
        every send. The seed (default 0) and a numeric flow key make both
        choices repeatable. The key defaults to an integer flow ID. For a
        Days replay pass its `spray_flow_key`.

        Replies retrace the first path unless you give a fixed `reply_path`.
        Paths can have different delays. Reordering can cause duplicate TCP
        ACKs and Go-back-N RoCE treats it as loss. Use selective recovery for
        RoCE. Days refuses to spray Go-back-N, HPCC and Swift. This method does
        not know the transport, so it cannot check.
        """
        key = flow_id if flow_key is None else flow_key
        if not isinstance(key, int):
            raise ValueError("Give an integer flow_key for spraying.")
        choices = spray_indices(len(paths), key, mode, seed)

        # A bad path must leave every switch untouched, so collect the outputs
        # locally first. A switch may be on just a few of the paths.
        first = paths[0]
        outputs: defaultdict[Hashable, SprayPorts] = defaultdict(SprayPorts)
        for index, path in enumerate(paths):
            self._check_path(path)
            if path[0] != first[0] or path[-1] != first[-1]:
                raise ValueError("All paths must start and end at the same pair of hosts.")
            if len(path) != len(first):
                raise ValueError("Give paths with the same number of links.")

            for u, v in pairwise(path[1:]):
                outputs[u].ports[index] = self.port_numbers[u, v]

        # Days counts sends when the host queues them. Its single link keeps
        # each flow's data in order, even when other flows interleave, a pause
        # holds the flow or the card waits for credits. The first switch sees
        # the same sequence, before any output can drop a packet.
        if outputs:
            outputs[first[1]].choices = choices

        self._install(flow_id, outputs, first, reply_path)

    def _install(
        self,
        flow_id: Hashable,
        outputs: Mapping[Hashable, int | SprayPorts],
        path: Sequence[Hashable],
        reply_path: Sequence[Hashable] | None,
    ) -> None:
        """Check the return path before writing either forwarding table."""
        if flow_id in self._routed:
            raise ValueError(f"Flow {flow_id!r} is already routed.")

        # On an undirected graph the reverse of a valid path is always valid.
        if reply_path is None:
            reply_path = path[::-1]
        else:
            self._check_path(reply_path)
            if reply_path[0] != path[-1] or reply_path[-1] != path[0]:
                raise ValueError(f"The reply path must go from {path[-1]!r} back to {path[0]!r}.")

        # A switch visited in just one direction needs only that table entry.
        for u, output in outputs.items():
            fib = cast(dict[Hashable, int | SprayPorts], self.switches[u].demux.fib)
            fib[flow_id] = output

        for u, v in pairwise(reply_path[1:]):
            self.switches[u].demux.feedback[flow_id] = self.port_numbers[u, v]

        # The sending host keeps the number of switches. An HPCC frame grows by
        # one stamp at each, and Swift allows more delay on a longer path.
        self.hosts[path[0]].switch_hops[flow_id] = len(path) - 2
        self._routed.add(flow_id)
