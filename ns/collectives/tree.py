"""AllReduce by reducing toward a root and broadcasting back down the edges.

The ranks form a tree. Each rank waits for the contributions of its children,
adds them to its own vector, and sends the result to its parent. The root then
holds the sum of everything and sends it back down the same edges. Two
algorithms build on this: the double tree, and NVLS, where one "head" is the
parent of all other ranks.
"""

from collections.abc import Sequence

from .message import Message, Schedule, check, rank_order, send, split


def _reduce_broadcast(
    messages: list[Message],
    data: range,
    parents: list[int],
    channel: int,
    *,
    nvls: bool = False,
) -> None:
    """A root is its own parent. Siblings can send in parallel.

    Append the messages that AllReduce the bytes `data` over one tree:
    `parents[r]` is the parent of rank r.
    """
    edges = [(p, c) for c, p in enumerate(parents) if c != p]

    # Number the upward sends before resolving joins on higher-ranked children.
    # A rank waits for the sends of all its children, and their ids follow from
    # their places in `edges`, even before they are appended.
    after: list[tuple[int, ...]] = [()] * len(parents)
    for i, (parent, _) in enumerate(edges, len(messages)):
        after[parent] += (i,)

    # Upward: each child sends when its own children have delivered. A leaf has
    # none and can start at once.
    for parent, child in edges:
        send(messages, child, parent, data, after[child], reduce=True, channel=channel)

    # The root still waits for its children. A relay waits for its parent.
    # Tree siblings go in forward distance order, NVLS peers in rank order.
    # (The forward distance is (child - parent) modulo the number of ranks.)
    if not nvls:
        edges.sort(key=lambda edge: (edge[1] - edge[0]) % len(parents))

    # Downward: replace each child's condition by the arrival of the result.
    # The root is nobody's child, so it keeps its contributions.
    for i, (_, child) in enumerate(edges, len(messages)):
        after[child] = (i,)
    for parent, child in edges:
        send(messages, parent, child, data, after[parent], channel=channel)


def _parents(ranks: int, heads: list[int]) -> list[int]:
    """Connect server heads in a binary tree and chain local ranks behind them.

    The "head" of a server is its rank that talks to other servers. `heads`
    lists them in the order of their places in the tree, the root first.
    """

    # Local chains: each rank's parent is the rank before it.
    parents = [r - 1 for r in range(ranks)]

    # The first head is the root.
    parents[heads[0]] = heads[0]

    # The head at place i joins the place that is `step` to the left or right.
    # Places with an odd index are leaves with step 1, places 2, 6, 10... are one
    # level up with step 2, and so on. It takes the parent on the right when
    # i // step leaves the remainder 1 modulo 4 and that place exists.
    for i in range(1, len(heads)):
        # The lowest set bit is the distance to the next level in Days.
        step = i & -i
        right = i // step % 4 == 1 and i + step < len(heads)
        parents[heads[i]] = heads[i + step if right else i - step]

    return parents


def double_tree_all_reduce(
    ranks: int, size: int, *, channels: int = 2, gpus_per_server: int = 1
) -> list[Message]:
    """NCCL double trees (Sanders et al.) with whole, unpipelined stripes.

    In one binary tree, the leaves (about half of the ranks) only send one
    stripe up and receive one down, while inner ranks carry two or three times
    as much. A double tree therefore cuts the vector in two and uses two trees
    at once, placed so that most ranks that relay in one tree are leaves in the
    other. (NCCL is NVIDIA's library of collectives.)

    With 4 ranks:

        stripe 0      0          stripe 1      3
                      |                        |
                      2                        1
                     / \\                      / \\
                    1   3                    2   0

    In stripe 0, ranks 1 and 3 send to rank 2 at once. When both have arrived,
    rank 2 sends the partial sum to rank 0. Rank 0 sends the result to rank 2,
    which passes it to 3 and 1. Stripe 1 does the same in its own tree, and the
    two do not wait for each other. A rank forwards a stripe only when the
    whole stripe has arrived, because it is not cut into smaller pieces
    ("unpipelined").

    Days mirrors even server counts and rotates odd ones by one position.
    In the odd case the first root can also relay the other stripe.

    Parameters
    ----------
    ranks: int
        the number of ranks.
    size: int
        the whole vector in bytes. The last stripe takes any remainder.
    channels: int
        the number of stripes, positive and even. Even-numbered stripes use the
        first tree and odd-numbered ones the second. Defaults to 2.
    gpus_per_server: int
        how many consecutive ranks are on each server. Only the first of them
        connects to other servers, and each later one to the rank before it.
        Defaults to 1.
    """
    check(ranks, size)
    if channels < 2 or channels % 2:
        raise ValueError("tree channels must come in pairs")
    if gpus_per_server < 1:
        raise ValueError("gpus_per_server must be positive")

    # The server heads in rank order make the first tree. The second tree takes
    # them in reverse (mirrored) or shifted forward by one place (rotated).
    first = list(range(0, ranks, gpus_per_server))
    second = first[1:] + first[:1] if len(first) % 2 else first[::-1]
    pair = [_parents(ranks, order) for order in (first, second)]

    # One AllReduce per stripe. A vector too small for all stripes has empty
    # ones, which send nothing.
    messages: list[Message] = []
    for i, data in enumerate(split(range(size), channels)):
        if data:
            _reduce_broadcast(messages, data, pair[i % 2], i)

    return rank_order(messages)


def nvls_all_reduce(
    ranks: int,
    size: int,
    head: int = 0,
    *,
    reduce: float = 0,
    heads: Sequence[int] | None = None,
    chunk_bytes: int | None = None,
) -> Schedule:
    """Model NCCL NVLink SHARP with one head or a repeating list of heads.

    With NVLink SHARP (NVLS), the switch between the GPUs of a server does the
    reduction itself: each GPU sends its data to the switch once, and the
    switch adds it up and multicasts the sum back to all of them. Here one rank,
    the head, stands for the switch: all others send it their stripe, and it
    sends each of them the sum. With 3 ranks and head 0:

        up      1 -> 0    2 -> 0           both at once
        down    0 -> 1    0 -> 2           each after both "up" messages

    With heads given, use them in order in place of head. Days splits each
    full round into one chunk per head and aligns a partial round to 16 KiB.
    Each multicast waits for its stripe's contributions.
    The head represents the switch and needs a link as fast as the switch.
    On NVLink the head takes reduce seconds to combine one stripe. A run
    without NVLink ignores reduce.

    For example, 151,073 bytes with heads [2, 0] and chunks of 65,536 bytes
    become one full round of two stripes and a partial round of 20,001 bytes.
    Half of that, rounded up to 16 KiB, is 16,384 bytes:

        stripe    head    offset    bytes
          0         2          0    65536
          1         0      65536    65536
          2         2     131072    16384
          3         0     147456     3617

    The stripes do not wait for one another.

    Parameters
    ----------
    ranks: int
        the number of ranks.
    size: int
        the whole vector in bytes.
    head: int
        the rank that stands for the switch. Defaults to 0.
    reduce: float
        the reduction time in seconds per stripe. Defaults to 0.
    heads: sequence of int or None
        distinct ranks that take turns as head. Defaults to None: `head` alone.
    chunk_bytes: int or None
        the bytes per head in a full round. Defaults to None: the whole vector.
    """
    check(ranks, size)
    heads = [head] if heads is None else heads
    valid = {h for h in heads if 0 <= h < ranks}
    if not valid or len(valid) != len(heads):
        raise ValueError("heads must be distinct participating ranks")
    if chunk_bytes is None:
        chunk_bytes = max(1, size)
    if chunk_bytes < 1:
        raise ValueError("chunk_bytes must be positive")
    if not 0 <= reduce < float("inf"):
        raise ValueError("reduce must be finite and nonnegative")

    # A "round" is one chunk for every head. `rest` is what does not fill a full
    # round, and `tail` the stripe size for it: one share per head, rounded up
    # to a multiple of 16 KiB (16384 bytes).
    count = len(heads)
    rest = size % (count * chunk_bytes)
    alignment = count * 16384
    tail = (rest + alignment - 1) // alignment * 16384

    # Cut off one stripe after another, giving the heads their turns.
    messages = Schedule(reduction=reduce)
    offset = i = 0
    while offset < size:
        width = chunk_bytes if offset < size - rest else tail
        data = range(offset, min(offset + width, size))

        # A tree of depth one: the head is everyone's parent, its own included.
        parents = [heads[i % count]] * ranks

        # The channel number is `ranks` plus the stripe number.
        _reduce_broadcast(messages, data, parents, ranks + i, nvls=True)
        offset += width
        i += 1

    return rank_order(messages)
