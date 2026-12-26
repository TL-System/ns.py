"""AllReduce by reducing toward a root and broadcasting back down the edges."""

from collections.abc import Iterator

from .message import Message, check, send, split


def _reduce_broadcast(
    messages: list[Message], ranks: int, data: range, edges: list[tuple[int, int]]
) -> None:
    """Edges list parents before descendants. Siblings can send in parallel."""
    incoming: list[tuple[int, ...]] = [()] * ranks
    for parent, child in reversed(edges):
        incoming[parent] += send(
            messages, child, parent, data, incoming[child], reduce=True
        )
    for parent, child in edges:
        incoming[child] = send(messages, parent, child, data, incoming[parent])


def _binary_tree(
    order: list[int], parent: int | None = None
) -> Iterator[tuple[int, int]]:
    """Yield parent-child edges in NCCL's power-of-two pattern."""
    if not order:
        return
    # Odd groups have a full binary tree with a perfect left subtree.
    # An even group has one extra rank, the root above that tree.
    pivot = (1 << (len(order).bit_length() - 1)) - 1 if len(order) % 2 else 0
    root = order[pivot]
    if parent is not None:
        yield parent, root
    yield from _binary_tree(order[:pivot], root)
    yield from _binary_tree(order[pivot + 1 :], root)


def double_tree_all_reduce(ranks: int, size: int) -> list[Message]:
    """Use two complementary binary trees, one per half (Sanders et al., NCCL)."""
    check(ranks, size)
    first = list(range(ranks))
    second = first[1:] + first[:1] if ranks % 2 else first[::-1]
    messages: list[Message] = []
    for order, data in zip((first, second), split(range(size), 2)):
        if data:
            _reduce_broadcast(messages, ranks, data, list(_binary_tree(order)))
    return messages


def nvls_all_reduce(ranks: int, size: int, head: int = 0) -> list[Message]:
    """Model one NVLink SHARP stripe with the head standing in for the switch."""
    check(ranks, size)
    if not 0 <= head < ranks:
        raise ValueError("head must be a participating rank")
    messages: list[Message] = []
    edges = [(head, peer) for peer in range(ranks) if peer != head]
    _reduce_broadcast(messages, ranks, range(size), edges)
    return messages
