"""Choose paths through a topology: shortest path, ECMP and packet spraying.

A path is a list of node IDs from the source to the destination. Data center
fabrics usually offer several shortest paths between two hosts, which are
called equal-cost paths. There are two ways to use them:

- ECMP (equal-cost multipath) gives each flow one path. A hash of the flow
  picks it, so all packets of the flow follow each other and stay in order.
- Spraying gives each packet its own choice of path. This spreads the load more
  evenly, but packets can arrive out of order.

Compute all_shortest_paths once per host pair, and pass the list to `ecmp` or
`fat_tree_ecmp` for one path, or to `Network.spray` for a choice per packet.
The function `spray` here answers a single question: which path would packet
number n of this flow take?

Entropy values
--------------
A sender does not have to know the paths to spray. It can write a small number
into each packet, the entropy value, and let each switch hash that number to
pick one of its outputs. The same value always leads down the same path, and
another value may lead down another one. A flow uses the values 0 to
`entropy_count` - 1, each once per round. Every round counts up or down from a
new starting value. When a reply reports congestion, `SprayFeedback` leaves out
the value concerned for a while.
ns.py works out the switches' answers ahead (`entropy_paths`), and the packet
carries the number of the resulting path.

Every draw depends only on its arguments. With feedback, congestion marks
also decide which values to skip. The code does not use Python's
built-in `hash`, which gives different values for strings and bytes in
different processes, nor a shared random generator, whose answers depend on who
else has drawn from it.

The functions that follow Days, a simulator written in Rust, reproduce its
numbers bit by bit, so that both simulators send a flow the same way.
"""

from collections import OrderedDict, defaultdict
from collections.abc import Callable, Hashable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from functools import cache, lru_cache
from hashlib import blake2b
from heapq import heappop, heappush
from itertools import count
from math import isqrt

import networkx as nx

from ns.topos.order import switch_key
from ns.utils.schedule import to_ns
from ns.utils.splitmix import mix


@dataclass(order=True)
class _Reached[Node]:
    """A node that the search has found. The heap compares only the distance."""

    links: int  # Distance from the source.
    node: Node = field(compare=False)


def shortest_path[Node: Hashable](graph: nx.Graph, src: Node, dst: Node) -> list[Node]:
    """Return one shortest path, the same one that Days picks.

    Shortest means the fewest links. Raises `nx.NetworkXNoPath` if `dst` cannot
    be reached. The answer depends on the names and tiers of the switches (see
    `ns.topos.order`), but not on the order in which the links were added.

    When several paths tie, all flows between two hosts take the same one. Use
    `ecmp` or `spray` to spread the load over all of them.
    """

    # Search outwards from the source, nearest nodes first, and remember from
    # where each node was reached first. That is the last link of its path.
    came_from = {src: src}
    heap = [_Reached(0, src)]

    while dst not in came_from:
        if not heap:
            raise nx.NetworkXNoPath(f"No path from {src} to {dst}")
        nearest = heappop(heap)
        neighbors = graph[nearest.node]

        if dst in neighbors:
            came_from[dst] = nearest.node
            continue

        # Other hosts are dead ends. Leave them out: Days searches a graph of
        # switches only, and extra heap entries would change the order of ties.
        switches = [v for v in neighbors if graph.nodes[v].get("type") != "host"]

        # Days visits the neighbors from the last to the first in its numbering.
        # Among nodes at the same distance, the heap decides who goes next:
        # Python's heapq moves equal entries exactly like the heap of Rust's
        # library, which Days uses. These two rules settle every tie.
        switches.sort(key=lambda v: switch_key(graph, v), reverse=True)
        for switch in switches:
            if switch not in came_from:
                came_from[switch] = nearest.node
                heappush(heap, _Reached(nearest.links + 1, switch))

    # Follow the links back from the destination.
    path = [dst]
    while path[-1] != src:
        path.append(came_from[path[-1]])
    return path[::-1]


def all_shortest_paths(graph: nx.Graph, src: int, dst: int) -> list[list[int]]:
    """Return all minimum-hop node paths in order, independent of link insertion.

    The paths are sorted by their node IDs. A hash can then pick a path by its
    position, and gets the same one however the graph was put together.
    """

    return sorted(nx.all_shortest_paths(graph, src, dst))


def _region(paths: Sequence[list[int]], flow_id: int, seed: int) -> int:
    """Divide the 64-bit hash space into contiguous regions (RFC 2992 §2.1).

    Returns the index of the path whose region holds the hash of this flow.
    This method is called "hash-threshold".
    """

    if not paths:
        raise ValueError("At least one path is required")

    # Hash the seed, both endpoints and the flow ID into a 64-bit number. The
    # two directions between a pair of hosts hash differently.
    src, dst = paths[0][0], paths[0][-1]
    key = f"{seed}:{src}:{dst}:{flow_id}:0".encode()
    value = int.from_bytes(blake2b(key, digest_size=8).digest(), "big")

    # Scale from [0, 2^64) to [0, len(paths)), in exact integer arithmetic.
    return value * len(paths) // (1 << 64)


def ecmp(paths: Sequence[list[int]], flow_id: int, seed: int = 0) -> list[int]:
    """Choose one equal-cost path for a flow using RFC 2992 hash-threshold.

    `paths` comes from `all_shortest_paths`. A different `seed` gives a
    different assignment of flows to paths.
    """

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

    Returns a 64-bit number for `fat_tree_ecmp`. It is computed from the traffic
    that the flow will carry, not from a flow ID, so every one of these values
    must describe the flow as Days sees it.

    Use host origin numbers, seconds and bytes. Count identical flows from
    duplicate=0. TCP uses a zero interval and its segment size as packet_size.
    See generator_seed and mix_traffic_seed in Days' src/scenario/compile.rs.

    Parameters
    ----------
    src: int
        origin number of the sending host, `net.hosts[node].origin.number` in a
        `Network`. It is not the node ID in the graph.
    dst: int
        origin number of the receiving host.
    packet_size: int
        size of each packet in bytes.
    size: int or None
        bytes the flow sends. Give either this or duration.
    duration: float or None
        seconds the flow sends for. TCP flows need size instead.
    initial_delay: float
        seconds before the flow starts. Defaults to 0.
    interval: float
        seconds between the packets of a constant flow, which must be positive.
        Ignored for TCP. Defaults to 0.
    transport: str
        "constant", "reno", "cubic" or "dctcp". Defaults to "constant".
    seed: int
        the scenario's seed. Defaults to 0.
    priority: int
        the flow's priority. Zero, the default, does not enter the hash.
    duplicate: int
        tells apart flows that agree in everything above: 0 for the first, 1
        for the second, and so on. Defaults to 0.
    """

    if (size is None) == (duration is None):
        raise ValueError("Give exactly one of size or duration.")

    # Days hashes each time as whole nanoseconds, and each name as the number
    # that its ASCII bytes spell. The spelling TPC in the transport tags is part
    # of Days' hash.
    tags = {"reno": b"TPC_RENO", "cubic": b"TPC_CUBI", "dctcp": b"TPC_DCTC"}
    gap = to_ns(interval) if transport == "constant" else 0

    # Reject combinations that Days has no traffic description for.
    if transport != "constant" and transport not in tags:
        raise ValueError("transport must be constant, reno, cubic or dctcp.")
    if transport == "constant" and gap <= 0:
        raise ValueError("A constant flow needs a positive interval.")
    if transport in tags and size is None:
        raise ValueError("TCP needs a byte size.")

    # The words go in the order in which Days mixes them. The long constant is a
    # fixed number that Days applies to every seed of this kind.
    base = seed ^ int.from_bytes(b"ECMP_HAS") ^ 0x6A09E667F3BCC909
    words = [base, int.from_bytes(b"EXPLICIT"), src, dst]

    # Days leaves out a priority of zero altogether.
    if priority:
        words.append(priority)

    # The traffic: start, spacing, packet size, then how the flow ends.
    words.extend((to_ns(initial_delay), gap, packet_size))
    if duration is None:
        assert size is not None
        words.extend((int.from_bytes(b"BYTES\0\0\0"), size))
    else:
        words.extend((int.from_bytes(b"DURATION"), to_ns(duration)))

    # A constant flow adds no tag.
    if transport in tags:
        words.append(int.from_bytes(tags[transport]))

    return mix(*words, duplicate)


def fat_tree_ecmp(paths: Sequence[list[int]], flow_hash: int) -> list[int]:
    """Choose among all_shortest_paths on an Al-Fares fat tree as in Days.

    Pass fat_tree_flow_hash(...) or a precomputed 64-bit hash for other
    workloads. Feedback follows the chosen path in reverse.

    Days decides hop by hop on the way up: the low half of the hash picks the
    aggregation switch, and across pods the high half picks one of the core
    switches above it. Going down there is only one way.
    """

    if not paths:
        raise ValueError("At least one path is required")

    # A path between pods has 7 nodes. A shorter one stays under a shared edge
    # switch (one path) or in one pod (one path per aggregation switch).
    if len(paths[0]) < 7:  # shared edge switch or same pod
        return paths[flow_hash % len(paths)]

    # Between pods there are (k/2)^2 paths, one per core switch, so `width` is
    # k/2. The sorted list has k/2 blocks of k/2 paths: one block for each
    # aggregation switch, one path in it for each core above that switch.
    width = isqrt(len(paths))  # sorted by aggregation group then core
    group, core = flow_hash % width, (flow_hash >> 32) % width
    return paths[group * width + core]


def spray_flow_key(seed: int, semantic_seed: int, src: int, dst: int, *, direction: int = 0) -> int:
    """Use Days' generator seed and host IDs to key one direction of a flow.

    Returns the `flow_key` that `spray` needs to repeat Days' choices. `seed` is
    the scenario's seed, and `semantic_seed` is the flow's generator seed in
    Days, a hash of the traffic the flow carries. `src` and `dst` are Days' host
    numbers. The direction is zero for data. Only replies that are routed by label
    have a key too, with `direction` 1 and `src` and `dst` exchanged.
    """

    return mix(seed ^ int.from_bytes(b"SPRAY_KE"), semantic_seed, direction, src, dst)


@lru_cache(maxsize=4096)
def _permutation(seed: int, key: int, epoch: int) -> tuple[int, int]:
    """Cache just the starting offset and direction for one round.

    A round, or `epoch`, is as many packets of a flow as there are paths. The
    result is the offset (not yet reduced to the number of paths) and the step,
    +1 or -1.
    """

    offset = mix(seed ^ int.from_bytes(b"SPRAY_OF"), key, epoch)
    descending = mix(seed ^ int.from_bytes(b"SPRAY_ST"), key, epoch) & 1
    return offset, -1 if descending else 1


def _spray_index(path_count: int, flow_key: int, packet_number: int, mode: str, seed: int) -> int:
    """Choose a path by its position in the list, as in Days."""

    # An independent draw for each (flow, packet number).
    if mode == "random":
        draw = mix(seed ^ int.from_bytes(b"SPRAY_RN"), flow_key, packet_number)
        return draw % path_count

    # Walk through the whole list once per round, forwards or backwards.
    if mode == "permute":
        epoch, position = divmod(packet_number, path_count)
        offset, stride = _permutation(seed, flow_key, epoch)
        return (offset + stride * position) % path_count

    raise ValueError("mode must be 'round_robin', 'random' or 'permute'")


def spray_indices(path_count: int, flow_key: int, mode: str, seed: int) -> Iterator[int]:
    """Give the first switch one path index per send, starting at send zero.

    The switch needs only the number of paths, so it need not keep or search
    the list of paths. Check the settings before the network installs a route.
    """
    if path_count < 1:
        raise ValueError("Give at least one path for spraying.")
    if mode not in ("random", "permute"):
        raise ValueError("Choose 'random', 'permute', 'ecmp' or 'feedback' as the spray mode.")
    if not isinstance(seed, int):
        raise ValueError("Give an integer seed for spraying.")

    return (_spray_index(path_count, flow_key, n, mode, seed) for n in count())


def entropy_paths(
    paths: Sequence[Sequence[Hashable]],
    switches: Iterable[Hashable],
    flow_key: int,
    seed: int,
) -> Callable[[int], int]:
    """Return a function from entropy value to path index, as in Days' ecmp_rank.

    Ultra Ethernet 1.0.2 §§3.6.16.1 and 3.6.16.3 vary the entropy value
    between packets. A fixed value always leads down the same path, so the
    switches' work is done just once, when the flow first uses the value.
    """
    if not isinstance(seed, int):
        raise ValueError("Give an integer seed for spraying.")

    # Network creates switches in Days' order. For example, in a fat tree
    # the edge switches come first, even though the graph numbers cores first.
    number = {switch: i for i, switch in enumerate(switches)}
    tagged_seed = seed ^ int.from_bytes(b"SPRAY_HP")

    @cache
    def choose(value: int) -> int:
        candidates = list(range(len(paths)))
        for hop in range(len(paths[0]) - 2):
            if len(candidates) == 1:
                break

            # Keep only paths through the chosen output. In a fat tree the
            # edge chooses an aggregation switch, then that switch picks a core.
            switch = paths[candidates[0]][hop + 1]
            outputs: defaultdict[Hashable, list[int]] = defaultdict(list)
            for index in candidates:
                outputs[paths[index][hop + 2]].append(index)
            if len(outputs) > 1:
                draw = mix(tagged_seed, flow_key, value, number[switch], hop)
                candidates = list(outputs.values())[draw % len(outputs)]
        return candidates[0]

    return choose


@dataclass
class SprayFeedback:
    """One flow's entropy permutation and holds (Ultra Ethernet 1.0.2 §3.6.16.4).

    The sending host keeps one of these for each flow that avoids marked values.
    The values are used round by round. One round has `entropy_count` positions
    and visits every value once, starting at some offset and going up or down by
    one, wrapping around. Offset and direction are drawn anew for every round.

    A "hold" bans a value for `hold_ns` nanoseconds after a reply reports that a
    packet with that value met congestion. Holds are ignored while at least
    `saturated_pct` percent of the values are held. With most values held, the
    few others would get all the traffic, and with all held there would be no
    value left to send.

    A small example with 4 values, a round that goes 2, 3, 0, 1, and
    `saturated_pct` 75. With value 3 held, the sends use 2, 0 and 1: position 1
    is skipped. With 3, 0 and 1 held, 75 percent of the values are held, so the
    holds are ignored and the sends use 2, 3, 0 and 1 again.
    """

    # From an entropy value to the index of the path it takes.
    path_of: Callable[[int], int]

    # How many values there are.
    entropy_count: int

    # The flow key and the seed, which fix the order of every round.
    key: int
    seed: int

    # How long a hold lasts, in ns, and the share of held values, in percent,
    # from which holds are ignored.
    hold_ns: int
    saturated_pct: int

    # Positions used so far, including skipped ones. Divided by
    # `entropy_count`, it gives the round and the place within the round.
    cursor: int = 0

    # Held value to the nanosecond at which its hold ends, earliest end first.
    held: OrderedDict[int, int] = field(default_factory=OrderedDict)

    def penalize(self, value: int, now_ns: int) -> None:
        """A marked reply starts a fresh hold, even for an already held value."""

        # All holds last equally long, so the latest mark expires last.
        self.held[value] = now_ns + self.hold_ns
        self.held.move_to_end(value)

    def choose(self, now_ns: int) -> tuple[int, int]:
        """Return the entropy value and path index at the time of this send."""

        # Expire holds only when the sender needs them. A value is free
        # again at the exact nanosecond its hold ends. The earliest end is in
        # front, so stop at the first hold that is still running.
        while self.held and next(iter(self.held.values())) <= now_ns:
            self.held.popitem(last=False)

        # Find the value at the cursor: which round, and where in it.
        size = self.entropy_count
        epoch, position = divmod(self.cursor, size)
        offset, stride = _permutation(self.seed, self.key, epoch)
        value = (offset + stride * position) % size
        self.cursor += 1

        # At saturation, use the original choice. Otherwise Days searches
        # within this round's permutation, even when the search wraps: step on
        # by the same stride until a value is free, and count each skipped
        # position as used. Below saturation at least one value is free, so the
        # search ends. The comparison is in whole numbers: held / size is less
        # than saturated_pct / 100.
        if len(self.held) * 100 < size * self.saturated_pct:
            while value in self.held:
                value = (value + stride) % size
                self.cursor += 1

        return value, self.path_of(value)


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

    The answer depends only on the arguments. No state is kept between packets,
    so the caller counts the sends of each flow.

    Parameters
    ----------
    paths: sequence of paths
        the equal-cost paths, from `all_shortest_paths`.
    flow_key: int
        identifies the flow.
    packet_number: int
        how many packets the flow has sent before this one. A retransmission
        counts as a new send, so it may take another path.
    mode: str
        "round_robin" (the default) takes the paths in turn, starting where a
        hash of the flow says. "random" draws a path for every packet, so a
        path can repeat. "permute" uses every path once per round, and each
        round has its own starting point and direction.
    seed: int
        changes all the choices. Defaults to 0.
    """

    if packet_number < 0:
        raise ValueError("packet_number must be nonnegative")
    if not paths:
        raise ValueError("At least one path is required")

    count = len(paths)

    # The next path in the list for each packet, wrapping around.
    if mode == "round_robin":
        return paths[(_region(paths, flow_key, seed) + packet_number) % count]

    return paths[_spray_index(count, flow_key, packet_number, mode, seed)]
