"""AllReduce by reducing toward a root and broadcasting back down the edges."""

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
    """A root is its own parent. Siblings can send in parallel."""
    edges = [(p, c) for c, p in enumerate(parents) if c != p]
    # Number the upward sends before resolving joins on higher-ranked children.
    after: list[tuple[int, ...]] = [()] * len(parents)
    for i, (parent, _) in enumerate(edges, len(messages)):
        after[parent] += (i,)
    for parent, child in edges:
        send(messages, child, parent, data, after[child], reduce=True, channel=channel)

    # The root still waits for its children. A relay waits for its parent.
    # Tree siblings go in forward distance order, NVLS peers in rank order.
    if not nvls:
        edges.sort(key=lambda edge: (edge[1] - edge[0]) % len(parents))
    for i, (_, child) in enumerate(edges, len(messages)):
        after[child] = (i,)
    for parent, child in edges:
        send(messages, parent, child, data, after[parent], channel=channel)


def _parents(ranks: int, heads: list[int]) -> list[int]:
    """Connect server heads in a binary tree and chain local ranks behind them."""
    parents = [r - 1 for r in range(ranks)]
    parents[heads[0]] = heads[0]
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

    Days mirrors even server counts and rotates odd ones by one position.
    In the odd case the first root can also relay the other stripe.
    """
    check(ranks, size)
    if channels < 2 or channels % 2:
        raise ValueError("tree channels must come in pairs")
    if gpus_per_server < 1:
        raise ValueError("gpus_per_server must be positive")
    first = list(range(0, ranks, gpus_per_server))
    second = first[1:] + first[:1] if len(first) % 2 else first[::-1]
    pair = [_parents(ranks, order) for order in (first, second)]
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

    With heads given, use them in order in place of head. Days splits each
    full round into one chunk per head and aligns a partial round to 16 KiB.
    Each multicast waits for its stripe's contributions.
    The head represents the switch and needs a link as fast as the switch.
    On NVLink the head takes reduce seconds to combine one stripe. A run
    without NVLink ignores reduce.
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

    count = len(heads)
    rest = size % (count * chunk_bytes)
    alignment = count * 16384
    tail = (rest + alignment - 1) // alignment * 16384
    messages = Schedule(reduction=reduce)
    offset = i = 0
    while offset < size:
        width = chunk_bytes if offset < size - rest else tail
        data = range(offset, min(offset + width, size))
        parents = [heads[i % count]] * ranks
        _reduce_broadcast(messages, data, parents, ranks + i, nvls=True)
        offset += width
        i += 1
    return rank_order(messages)
