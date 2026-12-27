"""Direct transfers with no dependencies inside the collective."""

from bisect import bisect_right, insort
from collections.abc import Iterable, Sequence
from itertools import accumulate, repeat

from ns.utils.splitmix import mix, stream

from .message import Message, Schedule, check, send


def send_recv(ranks: int, size: int) -> list[Message]:
    """Send one message from rank 0 to rank 1, as in Days' SendRecv."""
    check(ranks, size)
    if ranks != 2:
        raise ValueError("send_recv requires exactly two ranks")
    messages: list[Message] = []
    send(messages, 0, 1, range(size))
    return messages


def _dispatch(rows: Iterable[Sequence[int]]) -> list[Message]:
    """Each ordered pair has its own buffer. Start with the next rank."""
    messages = Schedule(all_to_all=True)
    for src, row in enumerate(rows):
        for step in range(1, len(row)):
            dst = (src + step) % len(row)
            send(messages, src, dst, range(row[dst]))
    return messages


def all_to_all(ranks: int, size: int) -> list[Message]:
    """Exchange equal blocks as in MPI_Alltoall, keeping the local block.

    Days drops the remainder after dividing size bytes among ranks. For
    size < ranks, which Days refuses, keep all bytes in the last block.
    """
    check(ranks, size)
    row = [size // ranks] * ranks
    if size < ranks:
        row[-1] = size
    return _dispatch(repeat(row, ranks))


def _weights(experts: int, skew: str, key: int) -> list[int]:
    """Shuffle popularity ranks once per matrix, independently of the draws."""
    if skew == "uniform":
        return [1] * experts
    if skew not in ("zipf", "zipf1"):
        raise ValueError("skew must be 'uniform' or 'zipf1'")
    order = list(range(1, experts + 1))
    draws = stream(mix(key ^ int.from_bytes(b"PERM")))
    for i in range(experts - 1, 0, -1):
        j = next(draws) % (i + 1)
        order[i], order[j] = order[j], order[i]
    return [(1 << 40) // rank for rank in order]


def expert_all_to_all(
    ranks: int,
    size: int,
    seed: int,
    *,
    tokens: int = 16,
    topk: int = 2,
    experts_per_rank: int = 2,
    matrix: int = 0,
    group: int = 0,
    skew: str = "zipf1",
    transpose: bool = False,
) -> list[Message]:
    """Model GShard dispatch with Days' uniform or Zipf(1) expert draws.

    Each source routes size bytes including local copies. Days uses equal
    copies. For uneven sizes the first copies get one extra byte each.
    Use the same seed, matrix and group with transpose=True for combine.
    """
    check(ranks, size)
    if tokens < 1 or experts_per_rank < 1:
        raise ValueError("tokens and experts_per_rank must be positive")
    experts = ranks * experts_per_rank
    if not 1 <= topk <= experts:
        raise ValueError("topk must be between 1 and the number of experts")

    key = mix(seed, matrix, group)
    weights = _weights(experts, skew.lower(), key)
    cumulative = list(accumulate(weights))
    width, extra = divmod(size, tokens * topk)
    rows = [[0] * ranks for _ in range(ranks)]
    for src in range(ranks):
        draws = stream(mix(key ^ (src + 1)))
        for token in range(tokens):
            remaining = cumulative[-1]
            chosen: list[tuple[int, int]] = []
            for i in range(topk):
                # Skip already chosen intervals in order, without replacement.
                point = next(draws) % remaining
                for start, weight in chosen:
                    if point >= start:
                        point += weight
                expert = bisect_right(cumulative, point)
                weight = weights[expert]
                insort(chosen, (cumulative[expert] - weight, weight))
                remaining -= weight
                dst = expert // experts_per_rank
                rows[src][dst] += width + (token * topk + i < extra)
    return _dispatch(zip(*rows) if transpose else rows)
