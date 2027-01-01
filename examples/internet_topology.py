"""How long does a packet take across a real backbone? Abilene from the Topology Zoo.

`ns/topos/internet_topo_zoo` has maps of real networks as GraphML files. Abilene linked
research networks in the United States: eleven cities, with their coordinates.

The program makes a switch of each city and gives each a host. Every link gets the delay
of light in glass over the distance between its two cities, and a rate of 10 Gbit/s.
`generate_flows` picks five random pairs of hosts and a shortest path for each. The first
flow goes from Seattle to Atlanta, a pair chosen by hand.

Each flow sends one packet of 1500 bytes. It takes 1.2 us on each link, and milliseconds
on the way: on a long network the delay is the distance.

Output:

     19.76 ms  Seattle - Denver - Kansas City - Indianapolis - Atlanta
     22.68 ms  Los Angeles - Houston - Atlanta - Washington DC - New York
      7.38 ms  Chicago - New York - Washington DC
      8.21 ms  Los Angeles - Sunnyvale - Seattle
      5.64 ms  Atlanta - Houston
      8.12 ms  Indianapolis - Kansas City - Denver

    uv run python examples/internet_topology.py
"""

import random
from math import asin, cos, radians, sin, sqrt
from pathlib import Path

import networkx as nx
import simpy

import ns.topos
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.topos.network import Network
from ns.topos.utils import generate_flows, read_topo

GLASS = 200_000  # km/s, the speed of light in a fiber


def distance(a: dict, b: dict) -> float:
    """Kilometers between two cities, over the surface of the earth."""
    lat1, lat2 = radians(a["Latitude"]), radians(b["Latitude"])
    lon = radians(b["Longitude"] - a["Longitude"])
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin(lon / 2) ** 2
    return 2 * 6371 * asin(sqrt(h))


def backbone() -> nx.Graph:
    """Read the map, and add what a `Network` needs: types, hosts and delays."""
    found = read_topo(str(Path(ns.topos.__file__).parent / "internet_topo_zoo/Abilene.graphml"))
    assert found is not None
    graph = nx.relabel_nodes(nx.Graph(found), dict(found.nodes(data="label")))
    nx.set_node_attributes(graph, "switch", "type")
    for a, b, edge in graph.edges(data=True):
        edge["delay"] = distance(graph.nodes[a], graph.nodes[b]) / GLASS
    for city in list(graph):
        graph.add_node(f"{city} host", type="host")
        graph.add_edge(city, f"{city} host")
    return graph


def main() -> None:
    random.seed(4)
    env = simpy.Environment()
    graph = backbone()
    net = Network(env, graph, rate=10e9)

    flows = generate_flows(graph, net.hosts, nflows=6)
    src, dst = "Seattle host", "Atlanta host"
    flows[0].src, flows[0].dst = src, dst
    flows[0].path = nx.shortest_path(graph, src, dst, weight="delay")

    sinks = []
    for flow_id, flow in flows.items():
        assert flow.path is not None
        net.route(flow_id, flow.path)
        sinks.append(PacketSink(env))
        net.hosts[flow.dst].receivers[flow_id] = sinks[-1]
        net.hosts[flow.src].tx.put(Packet(0, 1500, 0, flow_id=flow_id))
    env.run()

    for (flow_id, flow), sink in zip(flows.items(), sinks, strict=True):
        cities = " - ".join(str(city) for city in (flow.path or [])[1:-1])
        print(f"{sink.arrivals[flow_id][0] * 1e3:6.2f} ms  {cities}")


if __name__ == "__main__":
    main()
