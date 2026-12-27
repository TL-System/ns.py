"""Read a topology, make random flows, and write forwarding tables.

A switch needs a forwarding table that says, for each flow, which output port
leads to the next node. These helpers build such tables from the path of each
flow and store them on the nodes of the graph. A script that wires its own
devices then hands a node's table to the device. (`ns.topos.network.Network`
does its own wiring and numbers its ports differently, so it does not use these
tables.)
"""

from collections.abc import Callable, Iterable, Mapping
from random import sample
from typing import Any

import networkx as nx

from ns.flow.flow import ACK_ID_OFFSET, Flow


def read_topo(fname: str) -> nx.Graph | None:
    """Read a GraphML topology; unsupported suffixes print a message and return.

    GraphML is an XML format for graphs. The file name must end in ".graphml",
    or the function returns None. Node IDs read from a file are strings.
    """

    ftype = ".graphml"
    if fname.endswith(ftype):
        return nx.read_graphml(fname)
    else:
        print(f"{fname} is not GraphML")


def generate_flows(
    G: nx.Graph,
    hosts: Iterable[Any],
    nflows: int,
    size: float | None = None,
    start_time: float | None = None,
    finish_time: float | None = None,
    arrival_dist: Callable[[], float] | None = None,
    size_dist: Callable[[], float] | None = None,
) -> dict[int, Flow]:
    """Choose host pairs and one shortest path for each configured flow.

    Both choices are random, and come from Python's `random` module. Call
    `random.seed` first to get the same flows and paths in every run.

    Parameters
    ----------
    G: nx.Graph
        the topology.
    hosts: iterable
        the node IDs that can send and receive, at least two of them.
    nflows: int
        how many flows to make. Their IDs are 0 to nflows - 1.
    size: float or None
        bytes in each flow. Defaults to None, which sets no size.
    start_time: float or None
        second at which each flow starts. Defaults to None.
    finish_time: float or None
        second at which each flow ends. Defaults to None.
    arrival_dist: callable or None
        returns the seconds between two packets. Defaults to None.
    size_dist: callable or None
        returns the size of a packet in bytes. Defaults to None.

    The last five are stored on each `Flow` as given.
    """

    all_flows = {}
    for flow_id in range(nflows):
        # Two different hosts. Sorting first means that the draw does not depend
        # on the order in which `hosts` happens to list them.
        src, dst = sample(sorted(hosts), 2)
        all_flows[flow_id] = Flow(
            flow_id,
            src,
            dst,
            size=size,
            start_time=start_time,
            finish_time=finish_time,
            arrival_dist=arrival_dist,
            size_dist=size_dist,
        )

        # One of the equal-cost paths, each equally likely.
        all_flows[flow_id].path = sample(list(nx.all_shortest_paths(G, src, dst)), 1)[0]

    return all_flows


def generate_fib(
    G: nx.Graph,
    all_flows: Mapping[int, Flow],
    tcp: bool = False,
) -> nx.Graph:
    """Map each path's next hop to a local port, optionally adding reverse ACKs.

    The ports of a node are numbered from 0, in the order in which the graph
    lists its neighbors. The function replaces these four dicts on every node:

    - `port_to_nexthop`: port number to the neighbor on that port
    - `nexthop_to_port`: neighbor to the port that leads to it
    - `flow_to_port`: flow ID to the output port. It can serve as the `fib`
      (forwarding information base) of a `FIBDemux`.
    - `flow_to_nexthop`: flow ID to the next node on the flow's way

    The first two describe the wiring, so they cover all neighbors. The last two
    have entries only for flows that leave through the node.

    With `tcp=True`, the ACKs of flow `fid` travel as flow `fid + 10000`, over
    the data path in reverse. This suits a `TCPSink` that has no host.

    Parameters
    ----------
    G: nx.Graph
        the topology. The function changes it and returns it.
    all_flows: mapping
        flows by any key, each with a `fid` and a `path` of node IDs.
    tcp: bool
        whether to add routes for ACKs. Defaults to False.
    """

    # Check the IDs before the graph is touched.
    if tcp:
        # TCPSink (without a host) identifies ACKs as data flow ID + 10000. Those
        # IDs must remain disjoint from real data flows or later inserts silently
        # change routes.
        flow_ids: set[int] = set()
        for flow in all_flows.values():
            if not isinstance(flow.fid, int):
                raise ValueError("TCP ACK routing requires integer flow IDs.")
            flow_ids.add(flow.fid)
        if any(fid + ACK_ID_OFFSET in flow_ids for fid in flow_ids):
            raise ValueError("TCP ACK flow IDs collide with data flow IDs.")

    # Number each node's ports and start its flow tables empty.
    for n in G.nodes():
        node = G.nodes[n]

        node["port_to_nexthop"] = {}
        node["nexthop_to_port"] = {}

        for port, nh in enumerate(nx.neighbors(G, n)):
            node["nexthop_to_port"][nh] = port
            node["port_to_nexthop"][port] = nh

        node["flow_to_port"] = {}
        node["flow_to_nexthop"] = {}

    # Each link (a, z) of a path gives node `a` one entry for the flow. The
    # destination has no next hop, so it gets none for data.
    for f in all_flows:
        flow = all_flows[f]
        if flow.path is None:
            raise ValueError("Each routed flow requires a path.")

        path = list(zip(flow.path, flow.path[1:]))
        for seg in path:
            a, z = seg
            G.nodes[a]["flow_to_port"][flow.fid] = G.nodes[a]["nexthop_to_port"][z]
            G.nodes[a]["flow_to_nexthop"][flow.fid] = z

            # ACKs retrace the data path: node `z` sends them back to `a`, out of
            # the port on which the data came in.
            if tcp:
                assert isinstance(flow.fid, int)  # Validated above for ACK IDs.
                G.nodes[z]["flow_to_port"][flow.fid + ACK_ID_OFFSET] = G.nodes[z][
                    "nexthop_to_port"
                ][a]
                G.nodes[z]["flow_to_nexthop"][flow.fid + ACK_ID_OFFSET] = a

    return G
