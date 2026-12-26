"""Rail-optimized GPU fabric with one network attachment per GPU."""

from collections import Counter
from itertools import product

import networkx as nx


def build(gpus: int, gpus_per_server: int, nics_per_asw: int, psws: int) -> nx.Graph:
    """Build the single-ToR Spectrum-X layout described by SimAI and Days.

    Each segment contains up to nics_per_asw servers. GPUs at the same index
    in those servers share a rail switch (ASW). Every ASW connects to all
    psws spine switches. Only a single-segment fabric may be partially full.

    GPU host IDs start at zero. The server and rail attributes identify the
    GPU's location. Intra-server NVLink transfers are outside this graph.
    """
    if min(gpus, gpus_per_server, nics_per_asw, psws) < 1:
        raise ValueError("gpus, gpus_per_server, nics_per_asw, psws must be positive")
    servers, remainder = divmod(gpus, gpus_per_server)
    if remainder:
        raise ValueError("gpus must be a multiple of gpus_per_server")
    if servers > nics_per_asw and servers % nics_per_asw:
        raise ValueError("multiple segments must all be full")

    segments = max(1, servers // nics_per_asw)
    # SimAI reserves one NVSwitch ID per server between GPUs and ASWs.
    first_asw = gpus + servers
    first_psw = first_asw + segments * gpus_per_server
    rails = range(first_asw, first_psw)
    spines = range(first_psw, first_psw + psws)
    graph = nx.Graph(name=f"rail({gpus}, {gpus_per_server}, {nics_per_asw}, {psws})")
    for switch in rails:
        segment, index = divmod(switch - first_asw, gpus_per_server)
        graph.add_node(switch, type="switch", layer="rail", segment=segment, rail=index)
    graph.add_nodes_from(spines, type="switch", layer="spine")
    graph.add_edges_from(product(rails, spines), type="rail_spine")

    for gpu in range(gpus):
        server, index = divmod(gpu, gpus_per_server)
        segment = server // nics_per_asw
        switch = first_asw + segment * gpus_per_server + index
        graph.add_node(gpu, type="host", layer="host", server=server, rail=index)
        graph.add_edge(gpu, switch, type="host_rail")

    return graph


def _murmur3(seed: int, src: int, dst: int, sport: int, dport: int) -> int:
    """Appleby's MurmurHash3 x86-32 on three little-endian header words."""
    mask = 0xFFFFFFFF
    h = seed
    # GPU i has address 11.0.0.1 + 256*i. The source port comes first.
    for word in (0x0B000001 + 256 * src, 0x0B000001 + 256 * dst, sport | dport << 16):
        k = word * 0xCC9E2D51 & mask
        k = ((k << 15) | (k >> 17)) * 0x1B873593 & mask
        h ^= k
        h = (((h << 13) | (h >> 19)) * 5 + 0xE6546B64) & mask
    h ^= 12  # header length in bytes
    h = (h ^ (h >> 16)) * 0x85EBCA6B & mask
    h = (h ^ (h >> 13)) * 0xC2B2AE35 & mask
    return h ^ (h >> 16)


class ECMP:
    """Days' Spectrum-X rail routes. Use one instance per simulation."""

    def __init__(self, graph: nx.Graph) -> None:
        layers = nx.get_node_attributes(graph, "layer")
        self._asw = {v: next(graph.neighbors(v)) for v in graph if layers[v] == "host"}
        # The source ASW indexes spines in descending switch ID order.
        spines = (v for v in graph if layers[v] == "spine")
        self._spines = sorted(spines, reverse=True)
        self._counts: Counter[tuple[int, int]] = Counter()

    def routes(self, src: int, dst: int) -> tuple[list[int], list[int]]:
        """Call once per routed message in flow order for data and feedback."""
        if src == dst or src not in self._asw or dst not in self._asw:
            raise ValueError("rail ECMP requires two distinct GPU hosts")
        left, right = self._asw[src], self._asw[dst]
        sport = (10000 + self._counts[src, dst]) % 65536
        self._counts[src, dst] += 1
        if left == right:
            return [src, left, dst], [dst, left, src]
        count = len(self._spines)
        data = self._spines[_murmur3(left, src, dst, sport, 100) % count]
        ack = self._spines[_murmur3(right, dst, src, 100, sport) % count]
        return [src, left, data, right, dst], [dst, right, ack, left, src]
