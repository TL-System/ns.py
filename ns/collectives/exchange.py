"""Rank-local exchanges in rings and recursive halving and doubling."""

from collections.abc import Iterable

from .message import Message, check, send, split

type Transfer = tuple[int, int, range]  # sender, receiver, byte range


class _Exchanges:
    """Each rank waits for its previous send and receipt, across phases too."""

    def __init__(self, ranks: int) -> None:
        self.messages: list[Message] = []
        self.after: list[tuple[int, ...]] = [()] * ranks

    def step(self, transfers: Iterable[Transfer], *, reduce: bool) -> None:
        """Each rank can send once and receive once, in either order."""
        start = len(self.messages)
        for src, dst, data in transfers:
            send(self.messages, src, dst, data, self.after[src], reduce=reduce)

        # A send covers all its own prerequisites. If it was empty, retain them.
        sent = self.messages[start:]
        for m in sent:
            self.after[m.src] = (m.id,)
        for m in sent:
            self.after[m.dst] += (m.id,)

    def ring(self, group: range, data: range, *, reduce: bool) -> None:
        """Circulate partial reductions to their owners, or gather from them."""
        n = len(group)
        blocks = split(data, n)
        # Starting one block behind leaves block i at rank i after n - 1 hops.
        steps = range(1, n) if reduce else range(n - 1)
        for step in steps:
            transfers = [
                (src, group[(i + 1) % n], blocks[(i - step) % n])
                for i, src in enumerate(group)
            ]
            self.step(transfers, reduce=reduce)


def ring_reduce_scatter(ranks: int, size: int) -> list[Message]:
    """Reduce block i onto rank i, with any extra bytes in the last block."""
    check(ranks, size)
    plan = _Exchanges(ranks)
    plan.ring(range(ranks), range(size), reduce=True)
    return plan.messages


def ring_all_gather(ranks: int, size: int) -> list[Message]:
    """Gather the full vector starting with block i on rank i (Thakur et al.)."""
    check(ranks, size)
    plan = _Exchanges(ranks)
    plan.ring(range(ranks), range(size), reduce=False)
    return plan.messages


def ring_all_reduce(ranks: int, size: int) -> list[Message]:
    """Run Patarasuk and Yuan's ring reduce-scatter followed by all-gather."""
    check(ranks, size)
    plan = _Exchanges(ranks)
    plan.ring(range(ranks), range(size), reduce=True)
    plan.ring(range(ranks), range(size), reduce=False)
    return plan.messages


def ring_broadcast(ranks: int, size: int, root: int = 0) -> list[Message]:
    """Forward the whole vector around the ring, stopping before the root."""
    check(ranks, size)
    if not 0 <= root < ranks:
        raise ValueError("root must be a rank in the ring")
    messages: list[Message] = []
    after: tuple[int, ...] = ()
    for i in range(ranks - 1):
        src = (root + i) % ranks
        after = send(messages, src, (src + 1) % ranks, range(size), after)
    return messages


def hierarchical_all_reduce(
    ranks: int, size: int, gpus_per_server: int
) -> list[Message]:
    """BlueConnect with consecutive ranks on each server and one ring per GPU index."""
    check(ranks, size)
    if gpus_per_server < 1 or ranks % gpus_per_server:
        raise ValueError("gpus_per_server must be positive and divide ranks")
    plan = _Exchanges(ranks)
    servers = [range(i, i + gpus_per_server) for i in range(0, ranks, gpus_per_server)]
    for server in servers:
        plan.ring(server, range(size), reduce=True)
    for gpu, data in enumerate(split(range(size), gpus_per_server)):
        peers = range(gpu, ranks, gpus_per_server)
        plan.ring(peers, data, reduce=True)
        plan.ring(peers, data, reduce=False)
    for server in servers:
        plan.ring(server, range(size), reduce=False)
    return plan.messages


def halving_doubling_all_reduce(ranks: int, size: int) -> list[Message]:
    """Rabenseifner's recursive halving and doubling for power-of-two ranks."""
    check(ranks, size)
    if ranks & (ranks - 1):
        raise ValueError("ranks must be a power of two")
    plan = _Exchanges(ranks)
    held = [range(size)] * ranks
    rounds: list[list[Transfer]] = []
    for bit in range(ranks.bit_length() - 1):
        distance = 1 << bit
        transfers: list[Transfer] = []
        for src in range(ranks):
            halves = split(held[src], 2)
            keep = (src >> bit) & 1
            held[src] = halves[keep]
            transfers.append((src, src ^ distance, halves[1 - keep]))
        plan.step(transfers, reduce=True)
        rounds.append(transfers)

    # Return the now fully reduced halves over the same edges in reverse.
    for transfers in reversed(rounds):
        plan.step(((dst, src, data) for src, dst, data in transfers), reduce=False)
    return plan.messages
