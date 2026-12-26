"""Deterministic, hop-count routing on the undirected graphs in ns.topos.

Compute equal-cost paths once per host pair and reuse them for many flows.
For example, with a graph and a Flow, set
``flow.path = ecmp(all_shortest_paths(graph, src, dst), flow.fid, seed=7)``.
"""

from collections.abc import Sequence
from hashlib import blake2b

import networkx as nx


def shortest_path(graph: nx.Graph, src: int, dst: int) -> list[int]:
    """Return a shortest path, breaking ties by the smallest next node ID."""
    # Search backwards once to avoid enumerating all the tied paths.
    next_hops = nx.predecessor(graph, dst)
    if src not in next_hops:
        raise nx.NetworkXNoPath(f"No path from {src} to {dst}")
    path = [src]
    while path[-1] != dst:
        path.append(min(next_hops[path[-1]]))
    return path


def all_shortest_paths(graph: nx.Graph, src: int, dst: int) -> list[list[int]]:
    """Return all minimum-hop node paths in order, independent of link insertion."""
    return sorted(nx.all_shortest_paths(graph, src, dst))


def _flow_hash(
    paths: Sequence[list[int]], flow_id: int, seed: int, counter: int = 0
) -> int:
    """Make a stable 64-bit key from the ordered endpoints and numeric flow ID."""
    if not paths:
        raise ValueError("At least one path is required")
    src, dst = paths[0][0], paths[0][-1]
    key = f"{seed}:{src}:{dst}:{flow_id}:{counter}".encode()
    return int.from_bytes(blake2b(key, digest_size=8).digest(), "big")


def ecmp(paths: Sequence[list[int]], flow_id: int, seed: int = 0) -> list[int]:
    """Choose one equal-cost path for a flow using RFC 2992 hash-threshold."""
    key = _flow_hash(paths, flow_id, seed)
    # Each path owns one contiguous region of the 64-bit key space.
    return paths[key * len(paths) // (1 << 64)]
