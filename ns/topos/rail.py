"""Rail-optimized GPU fabric with one network attachment per GPU."""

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
