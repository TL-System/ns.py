"""Compute all_shortest_paths once per host pair for ECMP and spraying."""

from collections.abc import Sequence
from functools import lru_cache
from hashlib import blake2b
from math import isqrt

import networkx as nx

from ns.collectives.splitmix import mix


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


def _region(paths: Sequence[list[int]], flow_id: int, seed: int) -> int:
    """Divide the 64-bit hash space into contiguous regions (RFC 2992 §2.1)."""
    if not paths:
        raise ValueError("At least one path is required")
    src, dst = paths[0][0], paths[0][-1]
    key = f"{seed}:{src}:{dst}:{flow_id}:0".encode()
    value = int.from_bytes(blake2b(key, digest_size=8).digest(), "big")
    return value * len(paths) // (1 << 64)


def ecmp(paths: Sequence[list[int]], flow_id: int, seed: int = 0) -> list[int]:
    """Choose one equal-cost path for a flow using RFC 2992 hash-threshold."""
    return paths[_region(paths, flow_id, seed)]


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


def spray_flow_key(seed: int, semantic_seed: int, src: int, dst: int) -> int:
    """Use Days' generator seed and host IDs to key the forward direction."""
    return mix(seed ^ int.from_bytes(b"SPRAY_KE"), semantic_seed, 0, src, dst)


@lru_cache(maxsize=4096)
def _permutation(seed: int, key: int, epoch: int) -> tuple[int, int]:
    """Cache just the starting offset and direction for one round."""
    offset = mix(seed ^ int.from_bytes(b"SPRAY_OF"), key, epoch)
    descending = mix(seed ^ int.from_bytes(b"SPRAY_ST"), key, epoch) & 1
    return offset, -1 if descending else 1


def spray(
    paths: Sequence[list[int]],
    flow_key: int,
    packet_number: int,
    mode: str = "round_robin",
    seed: int = 0,
) -> list[int]:
    """Choose a path for a zero-based send, including retransmissions.

    Pass a numeric flow ID or, for exact replay, Days' spray_flow_key.
    Days implements Ultra Ethernet 1.0.2 §3.6.16.3 with random draws or
    a cyclic permutation in a seeded direction. Round-robin keeps one offset.
    """
    if packet_number < 0:
        raise ValueError("packet_number must be nonnegative")
    if not paths:
        raise ValueError("At least one path is required")
    count = len(paths)
    if mode == "round_robin":
        return paths[(_region(paths, flow_key, seed) + packet_number) % count]
    if mode == "random":
        draw = mix(seed ^ int.from_bytes(b"SPRAY_RN"), flow_key, packet_number)
        return paths[draw % count]
    if mode == "permute":
        epoch, position = divmod(packet_number, count)
        offset, stride = _permutation(seed, flow_key, epoch)
        return paths[(offset + stride * position) % count]
    raise ValueError("mode must be 'round_robin', 'random' or 'permute'")
