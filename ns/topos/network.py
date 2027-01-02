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
from typing import cast

import networkx as nx
import simpy

from ns.demux.adaptive import AdaptivePorts, Drill
from ns.demux.fib_demux import SprayPorts
from ns.demux.flow_label import FlowLabels, LabelPorts
from ns.host.host import Host
from ns.packet.packet import Packet
from ns.port.port import Port
from ns.port.wire import Wire
from ns.scheduler.base import Classifier, Scheduler, by_flow
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.pfc import PFC
from ns.scheduler.trim import Trim
from ns.switch.switch import FairPacketSwitch, SimplePacketSwitch
from ns.topos.order import sort_nodes
from ns.topos.routing import SprayFeedback, entropy_paths, spray_flow_key, spray_indices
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
    - For each direction a `Wire` in `wires[u, v]`. The sender's `out` points
      to this wire, even when its propagation delay is zero.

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

    With `adaptive`, the outputs of a switch choose together, so the switch counts
    as one sender: all its outputs have the same number, and `origin.slot` is the
    port number. After the hosts, the switches go by the order above.

    Traffic
    -------
    Call `route(flow_id, path)` for a fixed path or `spray(flow_id, paths)` to
    spread packets over several paths. In both cases a reply retraces the packet
    it answers unless you give a fixed return path. `route_by_label` and
    `route_adaptive` let the switches choose. Send via `hosts[src].tx` (make it
    the `out` of a source) and register receivers on the destination, as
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

    To add a stage between a sender and its link, connect
    `stage.out = ports[u, v].out`, then `ports[u, v].out = stage`. A sender may
    book arrivals directly on its wire, so use a tap instead of replacing
    `wire.put`.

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
    trim: Trim or None
        cuts data of `SelectiveRoCE` that finds no room at a switch output down
        to its headers, instead of dropping it (see `ns.scheduler.trim`). Needs
        `waiting_limit` or `ecn`. Not together with `pfc`, `credit`,
        `buffer_size` or "WFQ". Defaults to None.
    adaptive: bool
        whether switches may choose by load, with `route_adaptive`. All outputs
        of a switch then share its number (see above). Defaults to False.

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
        trim: Trim | None = None,
        adaptive: bool = False,
    ) -> None:
        # Refuse input that would otherwise fail later with a puzzling message.
        if graph.is_directed() or graph.is_multigraph() or any(nx.selfloop_edges(graph)):
            raise ValueError("Use a simple undirected graph without self-loops.")
        if waiting_limit < 0 or (buffer_size is not None and buffer_size < 0):
            raise ValueError("Packet limits must be nonnegative.")
        if trim is not None and buffer_size is not None:
            raise ValueError("Trimming needs a waiting_limit, not a buffer size.")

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
        self.wires: dict[Link, Wire] = {}

        # Whether switches stamp packets, and the flows that have a route.
        self.telemetry = telemetry
        self._routed: set[Hashable] = set()

        # Whether switches may choose among equal links by load (`route_adaptive`), and those that
        # do, by node name.
        self.adaptive = adaptive
        self.drills: dict[Hashable, Drill] = {}

        # Every attempt to send a packet gets a unique ID. Each host takes every
        # `process_count`-th number, starting at its own origin number, where
        # the count is that of all senders: two for each edge, or one for each
        # node if a switch counts as one sender.
        process_count = len(order) if adaptive else 2 * graph.number_of_edges()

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

            # Its selective RoCE senders check their settings against this.
            host.trim = trim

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

            switch_pfc = pfc.for_adaptive_switch() if adaptive and pfc is not None else pfc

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
                    pfc=switch_pfc,
                    credit=pools,
                    telemetry=telemetry,
                    trim=trim is not None,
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
                    pfc=switch_pfc,
                    credit=pools,
                    telemetry=telemetry,
                )

            # The one sequence of events of a switch whose outputs choose together.
            process = Origin(order[u])

            # Complain about a packet whose flow has no route, rather than drop it.
            switch.demux.default = _NoRoute()
            self.switches[u] = switch

            # Adjust each output to its link.
            for i, v in enumerate(neighbors):
                port = switch.ports[i]
                port.rate = graph[u][v].get("rate", rate)

                # The next free number in the network, or that of the switch. The
                # buffer in front of a scheduler gets the same one (for a plain
                # port they are one object).
                origin = process.output(i) if adaptive else Origin(len(self.ports))
                port.origin = switch.egress_ports[i].origin = origin

                # An ECN ramp limits the queue in bytes, which replaces the limit
                # in packets.
                port.waiting_limit = waiting_limit if ecn is None else 0
                if trim is not None:
                    assert isinstance(port, Scheduler)
                    port.set_trim(trim, last_hop=v in self.hosts)

                self.ports[u, v] = port
                self.port_numbers[u, v] = i

        # Every node exists now, so each sender can be connected to the far end.
        for link, ((u, v), tx) in enumerate(self.ports.items()):
            latency = graph[u][v].get("delay", delay)

            # Check the values that are actually used, from the edge or the default.
            if not isfinite(tx.rate) or tx.rate <= 0:
                raise ValueError(f"Link {u!r} to {v!r} needs a positive finite rate.")
            if not isfinite(latency) or latency < 0:
                raise ValueError(f"Link {u!r} to {v!r} needs a finite delay >= 0.")

            # Give the wire its sender's origin so arrivals use the link's
            # number to break ties, even when a sender books them ahead.
            wire = Wire(env, latency, wire_id=link, origin=tx.origin)
            tx.out = self.wires[u, v] = wire
            wire.out = self.hosts[v] if v in self.hosts else self.switches[v]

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
        self._install(flow_id, outputs, path, self._reply_ports(path, reply_path))

    def spray(
        self,
        flow_id: Hashable,
        paths: Sequence[Sequence[Hashable]],
        *,
        mode: str = "permute",
        seed: int = 0,
        flow_key: int | None = None,
        entropy_count: int | None = None,
        hold: float | None = None,
        saturated_pct: int | None = None,
        reply_path: Sequence[Hashable] | None = None,
    ) -> None:
        """Choose a path for every data packet, including each retransmission.

        Give equal-length paths between the same hosts, in the order returned
        by `ns.topos.routing.all_shortest_paths`. "permute" (the default)
        visits each path once per round. "random" draws independently for
        every send. "ecmp" needs an `entropy_count` (1 to 65536) and visits
        each of that many values once per round. Each switch hashes the value
        to pick an output, so several values can take the same path.

        "feedback" uses the same values, skipping each for `hold` seconds
        after a congestion echo. Once at least `saturated_pct` percent
        (1 to 100) are held, the sender ignores holds until that share falls.
        Only DCTCP, selective RoCE and DCQCN sources hear of marks. Any other
        flow sprays as with "ecmp".

        The seed (default 0) and a numeric flow key make the choices repeatable.
        The key defaults to an integer flow ID. For a Days replay pass its
        `spray_flow_key`.

        Each reply retraces the packet it answers. A reply takes no turn
        in the sequence. Give a fixed `reply_path` to override this choice.
        Paths can have different delays. Reordering can cause duplicate TCP
        ACKs and Go-back-N RoCE treats it as loss. Use selective recovery for
        RoCE. Days refuses to spray Go-back-N, HPCC and Swift. This method does
        not check them. It refuses only BBR, which would measure every
        reordered packet as a loss.
        """
        key = flow_id if flow_key is None else flow_key
        if not isinstance(key, int):
            raise ValueError("Give an integer flow_key for spraying.")
        if not paths:
            raise ValueError("Give at least one path for spraying.")

        # The four modes differ in who picks the path of a data packet:
        #
        #   "permute", "random"  the first switch takes the next path index from
        #                        a sequence over the paths.
        #   "ecmp"               the same, but the sequence runs over entropy
        #                        values, each turned into the path it takes.
        #   "feedback"           the sending host picks an entropy value when it
        #                        queues the packet, skipping values on hold.
        #
        # In every mode the packet then carries its path index, `spray_index`,
        # and each switch reads its output from its `SprayPorts`.

        # A bad path must leave every switch untouched, so collect the outputs
        # locally first. A switch may be on just a few of the paths.
        first = paths[0]
        outputs: defaultdict[Hashable, SprayPorts] = defaultdict(SprayPorts)
        reverse: defaultdict[Hashable, SprayPorts] = defaultdict(SprayPorts)
        for index, path in enumerate(paths):
            self._check_path(path)
            if path[0] != first[0] or path[-1] != first[-1]:
                raise ValueError("All paths must start and end at the same pair of hosts.")
            if len(path) != len(first):
                raise ValueError("Give paths with the same number of links.")

            for u, v in pairwise(path[1:]):
                outputs[u].ports[index] = self.port_numbers[u, v]
            if reply_path is None:
                # Index both directions by the forward choice. Even at a
                # shared switch the reply then knows which way to go.
                for u, v in pairwise(path[-2::-1]):
                    reverse[u].ports[index] = self.port_numbers[u, v]

        replies = reverse if reply_path is None else self._reply_ports(first, reply_path)
        host = self.hosts[first[0]]
        if not getattr(host.senders.get(flow_id), "accepts_spraying", True):
            raise ValueError("BBR takes reordered packets for lost.")

        if mode != "feedback" and (hold is not None or saturated_pct is not None):
            raise ValueError("Only feedback spraying uses hold and saturated_pct.")

        # Both entropy modes walk the values instead of the paths. `path_of`
        # says which path the switches' hashes give to each value.
        if mode in ("ecmp", "feedback"):
            if not isinstance(entropy_count, int) or not 1 <= entropy_count <= 65536:
                raise ValueError("Give an integer entropy_count from 1 to 65536.")
            path_of = entropy_paths(paths, self.switches, key, seed)

            if mode == "feedback":
                hold_ns = to_ns(hold) if hold is not None and isfinite(hold) else 0
                if hold_ns <= 0:
                    raise ValueError("Give a hold of at least one nanosecond after rounding.")
                if type(saturated_pct) is not int or not 1 <= saturated_pct <= 100:
                    raise ValueError("Give an integer saturated_pct from 1 to 100.")

                # "feedback": no switch gets a sequence of choices. The host
                # holds the state of the flow and writes both the value and the
                # path index into each packet.

                # A mark may return while the packet waits at the host. Only
                # the marks known at enqueue time can affect its path.
                self._install(flow_id, outputs, first, replies)
                host.sprayed_flows.add(flow_id)
                host.spray_feedback[flow_id] = SprayFeedback(
                    path_of, entropy_count, key, seed, hold_ns, saturated_pct
                )
                return

            # "ecmp": visit every value once per round, in the order that
            # "permute" uses for paths, and look up the path of each.
            choices = spray_indices(entropy_count, key, "permute", seed)
            if outputs:
                outputs[first[1]].path_of = path_of
        else:
            if entropy_count is not None:
                raise ValueError("Only ecmp and feedback spraying use entropy_count.")

            # "permute" visits each path once per round, "random" draws a path
            # for every send. Any other mode name is refused here.
            choices = spray_indices(len(paths), key, mode, seed)

        # Days counts sends when the host queues them. Its single link keeps
        # each flow's data in order, even when other flows interleave, a pause
        # holds the flow or the card waits for credits. The first switch sees
        # the same sequence, before any output can drop a packet.
        if outputs:
            outputs[first[1]].choices = choices

        self._install(flow_id, outputs, first, replies)
        host.sprayed_flows.add(flow_id)

    def route_by_label(
        self,
        flow_id: Hashable,
        paths: Sequence[Sequence[Hashable]],
        *,
        seed: int = 0,
        keys: tuple[int, int] | None = None,
    ) -> None:
        """Let every switch choose among equal links by a hash of the packet's flow label.

        Give all shortest paths between two hosts of a fat tree (`ns.topos.fattree`) or a rail fabric
        (`ns.topos.rail`), in the order of `ns.topos.routing.all_shortest_paths`. Data and replies
        choose separately: a reply carries the label of the data packet that it answers, and its
        switches hash it with a key of its own.

        Both `SwiftRoCE` and `FalconRoCE` set labels. They keep the first label unless you pass
        `plb=PLB()`. Call this method before creating the sender, which takes its labels from here.

        The seed (default 0) fixes all choices. `keys` holds the number that stands for the flow in
        the hashes, for data and for replies. By default both come from the seed, an integer flow ID
        and the numbers of the two hosts, through `spray_flow_key`.
        """
        if not isinstance(seed, int):
            raise ValueError("Give an integer seed for routing by label.")

        # Check everything first, so that a bad path leaves every switch untouched.
        self._check_equal_paths(paths, "routing by label")
        src, dst = paths[0][0], paths[0][-1]

        if keys is None:
            if not isinstance(flow_id, int):
                raise ValueError("Give keys= for a flow ID that is not an integer.")
            a, b = self.hosts[src].origin.number, self.hosts[dst].origin.number
            keys = (
                spray_flow_key(seed, flow_id, a, b),
                spray_flow_key(seed, flow_id, b, a, direction=1),
            )

        # One table for the data, one for the replies.
        data = self._label_ports(paths, seed, keys[0])
        reply = self._label_ports([path[::-1] for path in paths], seed, keys[1])
        self._install(flow_id, data, paths[0], reply)
        self.hosts[src].flow_labels[flow_id] = FlowLabels(seed, keys[0])

    def _label_ports(
        self, paths: Sequence[Sequence[Hashable]], seed: int, key: int
    ) -> dict[Hashable, LabelPorts]:
        """Collect the outputs of every switch on the paths, and its place on the way."""

        # The hash takes the number of the switch in the network, not its name.
        numbers = {switch: i for i, switch in enumerate(self.switches)}
        hops = {u: hop for path in paths for hop, u in enumerate(path[1:-1])}
        return {
            u: LabelPorts(seed=seed, key=key, switch=numbers[u], hop=hops[u], outputs=outputs)
            for u, outputs in self._outputs(paths).items()
        }

    def _outputs(self, paths: Sequence[Sequence[Hashable]]) -> dict[Hashable, list[int]]:
        """List the outputs of each switch on the paths, in the order of the nodes behind them."""
        outputs: defaultdict[Hashable, set[int]] = defaultdict(set)
        for path in paths:
            for u, v in pairwise(path[1:]):
                outputs[u].add(self.port_numbers[u, v])
        return {u: sorted(ports) for u, ports in outputs.items()}

    def _check_equal_paths(self, paths: Sequence[Sequence[Hashable]], method: str) -> None:
        """Check paths between two hosts of a fabric in which every switch knows the way."""
        if not paths:
            raise ValueError(f"Give at least one path for {method}.")
        for path in paths:
            self._check_path(path)
            if (path[0], path[-1], len(path)) != (paths[0][0], paths[0][-1], len(paths[0])):
                raise ValueError("Give paths of equal length between the same pair of hosts.")
        for leaf in (paths[0][1], paths[0][-2]):
            if self.graph.nodes[leaf].get("layer") not in ("edge", "rail"):
                raise ValueError(f"{method.capitalize()} needs a fat tree or a rail fabric.")

    def route_adaptive(
        self, flow_id: Hashable, paths: Sequence[Sequence[Hashable]], *, seed: int = 0
    ) -> None:
        """Let every switch send each packet to a lightly loaded one of its equal links.

        This is DRILL (see `ns.demux.adaptive`). Give all shortest paths between two hosts of a fat
        tree (`ns.topos.fattree`) or a rail fabric (`ns.topos.rail`), in the order of
        `ns.topos.routing.all_shortest_paths`. Links between the same two layers of switches need the
        same rate. ACKs, NACKs and CNPs choose just as data do. They share each switch's
        sequence of samples and its last choice with data going the same way.

        Packets can overtake each other, which a Go-back-N sender takes for loss. So
        `RoCEPacketGenerator` and `SwiftRoCE` refuse such a flow if it has more than one path. Use
        `SelectiveRoCE`, TCP, or a source without recovery.

        The seed (default 0) fixes the random samples and must be the same for all flows.
        `drills[switch]` holds the state of a switch that has a choice.

        The network must be made with `adaptive=True`, since that decides the numbers of its ports
        and packets.
        """
        if not self.adaptive:
            raise ValueError("Make the network with adaptive=True for adaptive routing.")
        if not isinstance(seed, int):
            raise ValueError("Give an integer seed for adaptive routing.")
        self._check_equal_paths(paths, "adaptive routing")
        self._check_stage_rates()

        # Check everything first, so that a bad call leaves every switch untouched.
        numbers = {switch: i for i, switch in enumerate(self.switches)}
        host = self.hosts[paths[0][0]]
        drills: dict[Hashable, Drill] = {}

        def ports_for(u: Hashable, ports: list[int]) -> AdaptivePorts:
            # With one way out, draw nothing even if other traffic has a choice here.
            if len(ports) == 1:
                return AdaptivePorts(outputs=ports)
            drill = drills.get(u) or self.drills.get(u)
            if drill is None:
                buffers = self.switches[u].egress_ports
                drill = Drill(host.env, seed, numbers[u], buffers, ports)
            if drill.seed != seed:
                raise ValueError("Use the same seed for all flows with adaptive routing.")
            if drill.outputs != ports:
                raise ValueError(f"Switch {u!r} has other outputs too. Give all shortest paths.")
            drills[u] = drill
            return AdaptivePorts(outputs=ports, drill=drill)

        data = {u: ports_for(u, ports) for u, ports in self._outputs(paths).items()}
        reverse = self._outputs([path[::-1] for path in paths])
        replies = {u: ports_for(u, ports) for u, ports in reverse.items()}
        if drills:
            sender = host.senders.get(flow_id)
            if sender is not None and not getattr(sender, "accepts_reordering", True):
                raise ValueError("Go-back-N and BBR take reordered packets for lost.")

        self._install(flow_id, data, paths[0], replies)
        self.drills.update(drills)
        if drills:
            host.reordered_flows.add(flow_id)

    def _check_stage_rates(self) -> None:
        """Refuse links of different rates between the same two layers (DRILL, section 3.4.3)."""
        rates: dict[frozenset[Hashable], float] = {}
        for (u, v), sender in self.ports.items():
            if u in self.switches and v in self.switches:
                stage = frozenset(self.graph.nodes[w].get("layer") for w in (u, v))
                if rates.setdefault(stage, sender.rate) != sender.rate:
                    raise ValueError(
                        "Adaptive routing needs the same rate on all links of a stage."
                    )

    def _reply_ports(
        self,
        path: Sequence[Hashable],
        reply_path: Sequence[Hashable] | None,
    ) -> dict[Hashable, int]:
        """Check a fixed return path and list its switch outputs."""
        # On an undirected graph the reverse of a valid path is always valid.
        if reply_path is None:
            reply_path = path[::-1]
        else:
            self._check_path(reply_path)
            if reply_path[0] != path[-1] or reply_path[-1] != path[0]:
                raise ValueError(f"The reply path must go from {path[-1]!r} back to {path[0]!r}.")
        return {u: self.port_numbers[u, v] for u, v in pairwise(reply_path[1:])}

    def _install(
        self,
        flow_id: Hashable,
        outputs: Mapping[Hashable, int | SprayPorts],
        path: Sequence[Hashable],
        replies: Mapping[Hashable, int | SprayPorts],
    ) -> None:
        """Install both forwarding tables after all paths have been checked."""
        if flow_id in self._routed:
            raise ValueError(f"Flow {flow_id!r} is already routed.")

        # A switch visited in just one direction needs only that table entry.
        for u, output in outputs.items():
            fib = cast(dict[Hashable, int | SprayPorts], self.switches[u].demux.fib)
            fib[flow_id] = output

        for u, output in replies.items():
            self.switches[u].demux.feedback[flow_id] = output

        # The sending host keeps the number of switches. An HPCC frame grows by
        # one stamp at each, and Swift allows more delay on a longer path.
        self.hosts[path[0]].switch_hops[flow_id] = len(path) - 2
        self._routed.add(flow_id)
