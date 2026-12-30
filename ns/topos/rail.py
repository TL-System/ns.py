r"""Rail-optimized GPU fabric with one network attachment per GPU.

GPUs sit in servers, several to a server, and each GPU has its own link into
the network. A "rail" is the set of GPUs that have the same position in their
servers. GPUs of one rail often talk to each other when a model is trained on
many GPUs, so they plug into the same switch, called the ASW (access switch, or
rail switch here).

A rail switch has room for a limited number of servers. Those servers and their
rail switches form a "segment", and each further segment has rail switches of
its own. A layer of spine switches, called PSWs, joins all the rail switches,
so that any GPU can reach any other.

For 8 GPUs, 2 GPUs per server, 2 servers per segment and 2 PSWs, the node IDs
are as follows. Every PSW links to every ASW.

    PSW (spine)                     16          17

    ASW (rail)            12        13          14        15
    rail                   0         1           0         1
    GPUs below           0, 2      1, 3        4, 6      5, 7
                         \_ segment 0 _/        \_ segment 1 _/

Server 0 holds GPUs 0 and 1, server 1 holds GPUs 2 and 3, and so on.

`build` returns the graph, and `ECMP` chooses the paths through it.
"""

from collections import Counter
from itertools import product

import networkx as nx

# The source port of the first message between two GPUs, as in Days.
FIRST_SOURCE_PORT = 10000


def build(gpus: int, gpus_per_server: int, nics_per_asw: int, psws: int) -> nx.Graph:
    """Build the single-ToR Spectrum-X layout described by SimAI and Days.

    "Single-ToR" means that each GPU links to one rail switch only. Spectrum-X
    is NVIDIA's Ethernet platform for GPU clusters. SimAI and Days are
    simulators.

    Each segment contains up to nics_per_asw servers. GPUs at the same index
    in those servers share a rail switch (ASW). Every ASW connects to all
    psws spine switches. Only a single-segment fabric may be partially full.

    GPU host IDs start at zero. The server and rail attributes identify the
    GPU's location. Intra-server NVLink transfers (over the direct wiring
    between the GPUs of one server) are outside this graph.

    Each node has a `type`, "switch" or "host", and a `layer`: "host", "rail"
    or "spine". A host also has `server` and `rail`, and a rail switch has
    `segment` and `rail`, all counted from 0. Each link has a `type`:
    "host_rail" or "rail_spine". Links have no rate or delay.

    Parameters
    ----------
    gpus: int
        total number of GPUs, a multiple of gpus_per_server.
    gpus_per_server: int
        GPUs in each server, which is also the number of rails.
    nics_per_asw: int
        servers in a segment. Each contributes one network card (NIC) to each
        rail switch.
    psws: int
        number of spine switches.

    All four must be positive.
    """
    if min(gpus, gpus_per_server, nics_per_asw, psws) < 1:
        raise ValueError("gpus, gpus_per_server, nics_per_asw, psws must be positive")

    # Only whole servers, and only whole segments once there are several.
    servers, remainder = divmod(gpus, gpus_per_server)
    if remainder:
        raise ValueError("gpus must be a multiple of gpus_per_server")
    if servers > nics_per_asw and servers % nics_per_asw:
        raise ValueError("multiple segments must all be full")

    segments = max(1, servers // nics_per_asw)

    # IDs run: GPUs, rail switches (segment by segment), spines. SimAI reserves
    # one NVSwitch ID per server between GPUs and ASWs. No node here uses those
    # IDs, but the gap keeps the switch IDs, which seed the ECMP hash, the same
    # as SimAI's.
    first_asw = gpus + servers
    first_psw = first_asw + segments * gpus_per_server
    rails = range(first_asw, first_psw)
    spines = range(first_psw, first_psw + psws)

    # The switches, and a link from every rail switch to every spine.
    graph = nx.Graph(name=f"rail({gpus}, {gpus_per_server}, {nics_per_asw}, {psws})")
    for switch in rails:
        segment, index = divmod(switch - first_asw, gpus_per_server)
        graph.add_node(switch, type="switch", layer="rail", segment=segment, rail=index)
    graph.add_nodes_from(spines, type="switch", layer="spine")
    graph.add_edges_from(product(rails, spines), type="rail_spine")

    # A GPU's position in its server picks the rail switch within its segment.
    for gpu in range(gpus):
        server, index = divmod(gpu, gpus_per_server)
        segment = server // nics_per_asw
        switch = first_asw + segment * gpus_per_server + index
        graph.add_node(gpu, type="host", layer="host", server=server, rail=index)
        graph.add_edge(gpu, switch, type="host_rail")

    return graph


def _murmur3(seed: int, src: int, dst: int, sport: int, dport: int) -> int:
    """Appleby's MurmurHash3 x86-32 on three little-endian header words.

    This is the hash a switch applies to a packet header to choose among equal
    paths. The words are the source address, the destination address, and both
    ports. The result is an unsigned 32-bit number, and `seed` differs from
    switch to switch.
    """

    # Python integers do not overflow, so the mask keeps the values to 32 bits.
    mask = 0xFFFFFFFF
    h = seed

    # GPU i has address 11.0.0.1 + 256*i. The source port comes first.
    for word in (0x0B000001 + 256 * src, 0x0B000001 + 256 * dst, sport | dport << 16):
        k = word * 0xCC9E2D51 & mask
        k = ((k << 15) | (k >> 17)) * 0x1B873593 & mask
        h ^= k
        h = (((h << 13) | (h >> 19)) * 5 + 0xE6546B64) & mask

    # Final mixing, so that every input bit can affect every output bit.
    h ^= 12  # header length in bytes
    h = (h ^ (h >> 16)) * 0x85EBCA6B & mask
    h = (h ^ (h >> 13)) * 0xC2B2AE35 & mask
    return h ^ (h >> 16)


class ECMP:
    """Days' Spectrum-X rail routes. Use one instance per simulation.

    ECMP means equal-cost multipath: a switch has several paths of the same
    length to choose from, here one through each spine. It decides by hashing
    the packet header, so packets with the same header take the same path.

    Each call to `routes` stands for one message from a GPU to another. Every
    message between the same ordered pair gets the next source port, starting
    at 10000, so successive messages may take different spines.

    The hash has no random input. The same calls in the same order give the
    same routes in every run, so a simulation can be repeated exactly.
    """

    def __init__(self, graph: nx.Graph) -> None:
        layers = nx.get_node_attributes(graph, "layer")

        # The rail switch of each GPU. A host has exactly one neighbor.
        self._asw = {v: next(graph.neighbors(v)) for v in graph if layers[v] == "host"}

        # A switch numbers its spines in descending switch ID order, as SimAI's
        # routing tables do. A hash picks a position in this list.
        spines = (v for v in graph if layers[v] == "spine")
        self._spines = sorted(spines, reverse=True)

        # Messages routed so far, for each ordered (source, destination) pair.
        self._counts: Counter[tuple[int, int]] = Counter()

    def routes(self, src: int, dst: int) -> tuple[list[int], list[int]]:
        """Return the data path and the feedback path of the next message.

        Call once per message that crosses the network, in flow order, also for
        one that a label routes (`Network.route_by_label`), as it takes a source
        port too. A call gives the paths of data and feedback. Both
        paths are lists of node IDs that start at their sender: the first runs
        from `src` to `dst`, the second from `dst` back to `src`. Feedback means
        ACKs, NACKs and congestion notifications.

        The two paths may cross different spines, because the receiver's rail
        switch hashes the feedback header on its own. Give a `Network` both
        paths from one call. A second call would allocate the next source port.

            path, reply = router.routes(src, dst)
            net.route(flow_id, path, reply_path=reply)
        """

        if src == dst or src not in self._asw or dst not in self._asw:
            raise ValueError("rail ECMP requires two distinct GPU hosts")

        left, right = self._asw[src], self._asw[dst]

        # Take this message's source port and count the message. A port is a
        # 16-bit number, so it wraps around after 65535.
        sport = (FIRST_SOURCE_PORT + self._counts[src, dst]) % 65536
        self._counts[src, dst] += 1

        # Under one rail switch there is only one path, and nothing to choose.
        if left == right:
            return [src, left, dst], [dst, left, src]

        # Each rail switch hashes with its own ID as the seed. The destination
        # port is 100. The feedback header has the addresses and ports swapped.
        count = len(self._spines)
        data = self._spines[_murmur3(left, src, dst, sport, 100) % count]
        ack = self._spines[_murmur3(right, dst, src, 100, sport) % count]

        return [src, left, data, right, dst], [dst, right, ack, left, src]
