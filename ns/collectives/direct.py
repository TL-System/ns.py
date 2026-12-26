"""Direct transfers with no dependencies inside the collective."""

from random import Random

from .message import Message, check, send, split


def send_recv(ranks: int, size: int) -> list[Message]:
    """Send one message from rank 0 to rank 1, as in Days' SendRecv."""
    check(ranks, size)
    if ranks != 2:
        raise ValueError("send_recv requires exactly two ranks")
    messages: list[Message] = []
    send(messages, 0, 1, range(size))
    return messages


def _dispatch(messages: list[Message], src: int, counts: list[int]) -> None:
    """Send a buffer packed by destination. The local part stays put."""
    offset = 0
    for dst, count in enumerate(counts):
        if src != dst:
            send(messages, src, dst, range(offset, offset + count))
        offset += count


def all_to_all(ranks: int, size: int) -> list[Message]:
    """Exchange size bytes per sender, with any remainder for the last rank.

    As in MPI_Alltoallv, sender i's block j goes into receiver j's slot i.
    The message offset indexes the send buffer.
    """
    check(ranks, size)
    counts = [len(block) for block in split(range(size), ranks)]
    messages: list[Message] = []
    for src in range(ranks):
        _dispatch(messages, src, counts)
    return messages


def expert_all_to_all(
    ranks: int,
    size: int,
    seed: int,
    *,
    tokens: int = 16,
    topk: int = 2,
    experts_per_rank: int = 2,
) -> list[Message]:
    """Model GShard dispatch by sampling distinct experts uniformly per token.

    Each sender's size includes all token copies, even local ones. The first
    copies get any extra bytes, one each. Pack copies in destination order
    and receive by source as in all_to_all.
    """
    check(ranks, size)
    if tokens < 1 or experts_per_rank < 1:
        raise ValueError("tokens and experts_per_rank must be positive")
    experts = range(ranks * experts_per_rank)
    if not 1 <= topk <= len(experts):
        raise ValueError("topk must be between 1 and the number of experts")

    rng = Random(seed)
    width, extra = divmod(size, tokens * topk)
    messages: list[Message] = []
    for src in range(ranks):
        counts = [0] * ranks
        for token in range(tokens):
            for i, expert in enumerate(rng.sample(experts, topk)):
                copy = token * topk + i
                counts[expert // experts_per_rank] += width + (copy < extra)
        _dispatch(messages, src, counts)
    return messages
