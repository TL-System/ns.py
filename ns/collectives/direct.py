"""Direct transfers with no dependencies inside the collective.

Every message here carries data that its sender has from the start and that its
receiver keeps as it is. No message therefore waits for another one: all of
them have an empty `after`.
"""

from bisect import bisect_right, insort
from collections.abc import Iterable, Sequence
from itertools import accumulate, repeat

from ns.utils.splitmix import mix, stream

from .message import Message, Schedule, check, send


def send_recv(ranks: int, size: int) -> list[Message]:
    """Send one message from rank 0 to rank 1, as in Days' SendRecv.

    This is the simplest collective, one point-to-point transfer: 0 -> 1.

    Parameters
    ----------
    ranks: int
        must be 2.
    size: int
        the bytes to send.
    """
    check(ranks, size)
    if ranks != 2:
        raise ValueError("send_recv requires exactly two ranks")
    messages: list[Message] = []
    send(messages, 0, 1, range(size))
    return messages


def _dispatch(rows: Iterable[Sequence[int]]) -> Schedule:
    """Each ordered pair has its own buffer. Start with the next rank.

    `rows[src][dst]` is the number of bytes that rank src has for rank dst.
    """

    # `all_to_all` tells NVLink that a rank's sends share its port at once.
    messages = Schedule(all_to_all=True)
    for src, row in enumerate(rows):
        # Go to src + 1, src + 2 and so on around the ranks. Step 0, the rank
        # itself, is left out: its own block does not travel. Every message
        # starts at byte 0 of its pair's buffer.
        for step in range(1, len(row)):
            dst = (src + step) % len(row)
            send(messages, src, dst, range(row[dst]))

    return messages


def all_to_all(ranks: int, size: int) -> Schedule:
    """Exchange equal blocks as in MPI_Alltoall, keeping the local block.

    All-to-all gives every rank a different block of every other rank's vector.
    Each rank cuts its vector into one block per rank and sends block d to
    rank d, all at once. With 3 ranks the messages are, in this order:

        0 -> 1   0 -> 2   1 -> 2   1 -> 0   2 -> 0   2 -> 1

    Each carries size // 3 bytes. (MPI is the Message Passing Interface, a
    standard library of parallel computing.)

    Days drops the remainder after dividing size bytes among ranks. For
    size < ranks, which Days refuses, keep all bytes in the last block.

    Parameters
    ----------
    ranks: int
        the number of ranks.
    size: int
        the bytes of each rank's vector, its own block included.
    """
    check(ranks, size)
    row = [size // ranks] * ranks
    if size < ranks:
        row[-1] = size

    # All senders have the same row.
    return _dispatch(repeat(row, ranks))


def _weights(experts: int, skew: str, key: int) -> list[int]:
    """Shuffle popularity ranks once per matrix, independently of the draws.

    The weight of an expert says how likely a token is to pick it. With
    "uniform" all weights are 1. With Zipf(1), the expert of popularity rank p
    (1, 2, 3, ...) has weight 2^40 // p, so the second is half as popular as
    the first, the third a third as popular. The weights are integers, so that
    no rounding of floats can differ from Days.
    """
    if skew == "uniform":
        return [1] * experts
    if skew not in ("zipf", "zipf1"):
        raise ValueError("skew must be 'uniform' or 'zipf1'")

    # Decide which expert gets which popularity rank, with a Fisher-Yates
    # shuffle: swap each position with a random one at or before it. "PERM" in
    # the seed gives the shuffle its own stream of random numbers.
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
) -> Schedule:
    """Model GShard dispatch with Days' uniform or Zipf(1) expert draws.

    A "mixture of experts" model has many small networks, the experts, spread
    over the ranks. Each token (a piece of the input) is processed by only
    `topk` of them. The "dispatch" all-to-all sends a copy of each token to the
    ranks of its chosen experts, and the "combine" all-to-all brings the
    results back. Popular experts get more tokens, so the blocks of this
    all-to-all have unequal sizes (GShard describes this scheme).

    For example, `expert_all_to_all(4, 17, seed=7, tokens=2,
    experts_per_rank=1)` routes these bytes from each source (row) to each rank
    (column). The diagonal stays local and is not sent:

                  to 0   to 1   to 2   to 3
        from 0      4      8      0      5
        from 1      9      4      4      0
        from 2      4      0      4      9
        from 3      4      0      8      5

    Each source routes size bytes including local copies. Days uses equal
    copies. For uneven sizes the first copies get one extra byte each.
    Use the same seed, matrix and group with transpose=True for combine.

    The messages all start at once and follow the order of `all_to_all`. A pair
    with no bytes has no message.

    Parameters
    ----------
    ranks: int
        the number of ranks.
    size: int
        the bytes that each rank routes, over all its tokens and copies.
    seed: int
        the seed of the random draws.
    tokens: int
        the tokens of each rank. Defaults to 16.
    topk: int
        the distinct experts that each token picks. Defaults to 2.
    experts_per_rank: int
        the experts on each rank: expert e is on rank e // experts_per_rank.
        Defaults to 2.
    matrix, group: int
        tell apart the routing matrices of one run, for example one per layer.
        Both default to 0.
    skew: str
        "zipf1" (or "zipf") or "uniform", in any case. Defaults to "zipf1".
    transpose: bool
        send the transposed matrix, the combine step. Defaults to False.
    """
    check(ranks, size)
    if tokens < 1 or experts_per_rank < 1:
        raise ValueError("tokens and experts_per_rank must be positive")
    experts = ranks * experts_per_rank
    if not 1 <= topk <= experts:
        raise ValueError("topk must be between 1 and the number of experts")

    # One number stands for (seed, matrix, group) and drives all draws.
    key = mix(seed, matrix, group)
    weights = _weights(experts, skew.lower(), key)

    # Lay the experts side by side on a line, each as long as its weight.
    # cumulative[e] is where the interval of expert e ends.
    cumulative = list(accumulate(weights))

    # Divide the bytes among all copies. `extra` copies get one byte more.
    width, extra = divmod(size, tokens * topk)
    rows = [[0] * ranks for _ in range(ranks)]
    for src in range(ranks):
        # Each source has its own stream of random numbers.
        draws = stream(mix(key ^ (src + 1)))
        for token in range(tokens):
            # The length of the line not yet taken, and the intervals that this
            # token has taken, as (start, length) sorted by start.
            remaining = cumulative[-1]
            chosen: list[tuple[int, int]] = []
            for i in range(topk):
                # Skip already chosen intervals in order, without replacement.
                # A point is drawn on what remains of the line, and moved right
                # past every taken interval that starts at or before it.
                point = next(draws) % remaining
                for start, weight in chosen:
                    if point >= start:
                        point += weight

                # The expert whose interval holds the point. Take it off the line.
                expert = bisect_right(cumulative, point)
                weight = weights[expert]
                insort(chosen, (cumulative[expert] - weight, weight))
                remaining -= weight

                # Add this copy to the block for the expert's rank.
                dst = expert // experts_per_rank
                rows[src][dst] += width + (token * topk + i < extra)

    # zip(*rows) swaps rows and columns: what i sent to j, j now sends to i.
    return _dispatch(zip(*rows) if transpose else rows)
