"""Deterministic, hop-count routing on the undirected graphs in ns.topos.

Compute ``paths = all_shortest_paths(graph, src, dst)`` once per host pair.
Set ``flow.path = ecmp(paths, flow.fid, seed=7)`` for a fixed flow route,
or call ``spray(paths, flow.fid, n, "permutation", seed=7)`` on each send.
"""

from collections.abc import Sequence
from functools import lru_cache
from hashlib import blake2b
from math import isqrt
from random import Random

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


def _flow_key(paths: Sequence[list[int]], flow_id: int, seed: int) -> str:
    """Identify a flow by the ordered endpoints and numeric flow ID."""
    if not paths:
        raise ValueError("At least one path is required")
    src, dst = paths[0][0], paths[0][-1]
    return f"{seed}:{src}:{dst}:{flow_id}"


def _region(flow: str, count: int, counter: int = 0) -> int:
    """Divide the 64-bit hash space into contiguous regions (RFC 2992 §2.1)."""
    key = f"{flow}:{counter}".encode()
    value = int.from_bytes(blake2b(key, digest_size=8).digest(), "big")
    return value * count // (1 << 64)


def ecmp(paths: Sequence[list[int]], flow_id: int, seed: int = 0) -> list[int]:
    """Choose one equal-cost path for a flow using RFC 2992 hash-threshold."""
    flow = _flow_key(paths, flow_id, seed)
    return paths[_region(flow, len(paths))]


def fat_tree_ecmp(paths: Sequence[list[int]], flow_hash: int) -> list[int]:
    """Choose among all_shortest_paths on an Al-Fares fat tree as in Days.

    Pass Days' 64-bit hash. Flow lacks the full traffic and duplicate
    identity used to derive it. Feedback follows the chosen path in reverse.
    """
    if not paths:
        raise ValueError("At least one path is required")
    if len(paths[0]) < 7:  # shared edge switch or same pod
        return paths[flow_hash % len(paths)]
    width = isqrt(len(paths))  # sorted by aggregation group then core
    group, core = flow_hash % width, (flow_hash >> 32) % width
    return paths[group * width + core]


@lru_cache(maxsize=4096)
def _permutation(flow: str, round_number: int, count: int) -> tuple[int, ...]:
    """Reuse a round's shuffle without retaining the caller's paths or graph."""
    order = list(range(count))
    Random(f"{flow}:{round_number}").shuffle(order)
    return tuple(order)


def spray(
    paths: Sequence[list[int]],
    flow_id: int,
    packet_number: int,
    mode: str = "round_robin",
    seed: int = 0,
) -> list[int]:
    """Choose a path for a zero-based send, including retransmissions.

    Model oblivious spraying (Ultra Ethernet 1.0, §3.6.16.3) directly over
    paths. Round-robin starts at a seeded offset, random draws with
    replacement, and permutation shuffles once per round of len(paths) sends.
    Packets may be queried in any order.
    """
    if packet_number < 0:
        raise ValueError("packet_number must be nonnegative")
    flow = _flow_key(paths, flow_id, seed)
    count = len(paths)
    if mode == "round_robin":
        start = _region(flow, count)
        return paths[(start + packet_number) % count]
    if mode == "random":
        return paths[_region(flow, count, packet_number)]
    if mode == "permutation":
        round_number, position = divmod(packet_number, count)
        order = _permutation(flow, round_number, count)
        return paths[order[position]]
    raise ValueError("mode must be 'round_robin', 'random' or 'permutation'")
