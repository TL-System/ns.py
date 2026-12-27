"""Compute all_shortest_paths once per host pair for ECMP and spraying."""

from collections.abc import Sequence
from functools import lru_cache
from hashlib import blake2b
from math import isqrt

import networkx as nx

from ns.utils.schedule import to_ns
from ns.utils.splitmix import mix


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


def fat_tree_flow_hash(
    src: int,
    dst: int,
    *,
    packet_size: int,
    size: int | None = None,
    duration: float | None = None,
    initial_delay: float = 0,
    interval: float = 0,
    transport: str = "constant",
    seed: int = 0,
    priority: int = 0,
    duplicate: int = 0,
) -> int:
    """Days' fat-tree ECMP hash for one explicit constant or TCP flow.

    Use host origin numbers, seconds and bytes. Count identical flows from
    duplicate=0. TCP uses a zero interval and its segment size as packet_size.
    See generator_seed and mix_traffic_seed in Days' src/scenario/compile.rs.
    """
    if (size is None) == (duration is None):
        raise ValueError("Give exactly one of size or duration.")
    # The spelling TPC in the transport tags is part of Days' hash.
    tags = {"reno": b"TPC_RENO", "cubic": b"TPC_CUBI", "dctcp": b"TPC_DCTC"}
    gap = to_ns(interval) if transport == "constant" else 0
    if transport != "constant" and transport not in tags:
        raise ValueError("transport must be constant, reno, cubic or dctcp.")
    if transport == "constant" and gap <= 0:
        raise ValueError("A constant flow needs a positive interval.")
    if transport in tags and size is None:
        raise ValueError("TCP needs a byte size.")

    base = seed ^ int.from_bytes(b"ECMP_HAS") ^ 0x6A09E667F3BCC909
    words = [base, int.from_bytes(b"EXPLICIT"), src, dst]
    if priority:
        words.append(priority)
    words.extend((to_ns(initial_delay), gap, packet_size))
    if duration is None:
        assert size is not None
        words.extend((int.from_bytes(b"BYTES\0\0\0"), size))
    else:
        words.extend((int.from_bytes(b"DURATION"), to_ns(duration)))
    if transport in tags:
        words.append(int.from_bytes(tags[transport]))
    return mix(*words, duplicate)


def fat_tree_ecmp(paths: Sequence[list[int]], flow_hash: int) -> list[int]:
    """Choose among all_shortest_paths on an Al-Fares fat tree as in Days.

    Pass fat_tree_flow_hash(...) or a precomputed 64-bit hash for other
    workloads. Feedback follows the chosen path in reverse.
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
