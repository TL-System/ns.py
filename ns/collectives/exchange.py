"""Rank-local exchanges in rings and recursive halving and doubling."""

from collections.abc import Iterable, Sequence

from .message import Message, Ring, Schedule, check, rank_order, send, split

type Transfer = tuple[int, int, range]  # sender, receiver, byte range
type Channels = Sequence[Sequence[int]]


def _orders(ranks: int, channels: Channels | None) -> Channels:
    if channels is None:
        return [range(ranks)]
    if not channels or any(sorted(order) != list(range(ranks)) for order in channels):
        raise ValueError("each channel must be a permutation of the ranks")
    return channels


class _Exchanges:
    """Each rank waits for its previous send and receipt, across phases too."""

    def __init__(self, messages: list[Message], ranks: int, channel: int = 0) -> None:
        self.messages = messages
        self.channel = channel
        self.after: list[tuple[int, ...]] = [()] * ranks

    def step(self, transfers: Iterable[Transfer], *, reduce: bool) -> None:
        """Each rank can send once and receive once, in either order."""
        start = len(self.messages)
        for src, dst, data in transfers:
            send(
                self.messages,
                src,
                dst,
                data,
                self.after[src],
                reduce=reduce,
                channel=self.channel,
            )

        # A send covers all its own prerequisites. If it was empty, retain them.
        sent = self.messages[start:]
        for m in sent:
            self.after[m.src] = (m.id,)
        for m in sent:
            self.after[m.dst] += (m.id,)

    def ring(
        self, group: Sequence[int], blocks: list[range], *, reduce: bool, first: int = 0
    ) -> None:
        """Send the block `first` positions ahead, then forward each receipt."""
        n = len(group)
        for step in range(n - 1):
            transfers = [
                (src, group[(i + 1) % n], blocks[(i + first - step) % n])
                for i, src in enumerate(group)
            ]
            self.step(transfers, reduce=reduce)


def _rings(
    ranks: int, size: int, channels: Channels | None, *, scatter: bool, gather: bool
) -> list[Message]:
    check(ranks, size)
    orders = _orders(ranks, channels)
    count = len(orders)

    # Explicit channels use Days' UniformFloor, interleaved within each rank.
    if channels is not None:
        if 0 < size < ranks * count:
            raise ValueError("each channel needs at least one byte per rank")
        size -= size % (ranks * count)
    parts = split(range(size), ranks * count)

    # Each phase takes one step per peer. AllReduce runs both phases.
    steps = ranks - 1
    if scatter and gather:
        steps *= 2

    # For a ring on one server, Days assumes one channel per rank unless
    # the caller gave explicit channels. Keep this separate from the orders
    # used to generate individual messages for a ring spanning servers.
    local_channels = ranks if channels is None else count
    ring = Ring(
        steps=steps,
        channels=local_channels,
        bytes_per_channel=size // ranks // local_channels,
    )
    messages = Schedule(ring=ring)

    for channel, order in enumerate(orders):
        plan = _Exchanges(messages, ranks, channel)
        blocks = [parts[r * count + channel] for r in order]
        if scatter:
            plan.ring(order, blocks, reduce=True)
        if gather:
            plan.ring(order, blocks, reduce=False, first=1 if scatter else 0)
    return rank_order(messages)


def ring_reduce_scatter(
    ranks: int, size: int, *, channels: Channels | None = None
) -> list[Message]:
    """As in Days, reduce each block onto its origin's predecessor in the ring."""
    return _rings(ranks, size, channels, scatter=True, gather=False)


def ring_all_gather(ranks: int, size: int, *, channels: Channels | None = None) -> list[Message]:
    """Gather the full vector starting with block i on rank i (Thakur et al.)."""
    return _rings(ranks, size, channels, scatter=False, gather=True)


def ring_all_reduce(ranks: int, size: int, *, channels: Channels | None = None) -> list[Message]:
    """Patarasuk and Yuan's ring with Days' remainder in the last block.

    Explicit channels are independent rank permutations. As in Days, each
    carries equal chunks of size // ranks // len(channels) bytes, and any
    remainder is not sent.
    """
    return _rings(ranks, size, channels, scatter=True, gather=True)


def ring_broadcast(
    ranks: int, size: int, root: int = 0, *, channels: Channels | None = None
) -> list[Message]:
    """Forward one stripe per ring from the root, stopping before it wraps."""
    check(ranks, size)
    if not 0 <= root < ranks:
        raise ValueError("root must be a rank in the ring")
    messages: list[Message] = []
    orders = _orders(ranks, channels)
    if 0 < size < len(orders):
        raise ValueError("each broadcast channel needs at least one byte")
    for channel, data in enumerate(split(range(size), len(orders))):
        order = orders[channel]
        start = order.index(root)
        after: tuple[int, ...] = ()
        for i in range(start, start + ranks - 1):
            src, dst = order[i % ranks], order[(i + 1) % ranks]
            after = send(messages, src, dst, data, after, channel=channel)
    return rank_order(messages)


def hierarchical_all_reduce(ranks: int, size: int, gpus_per_server: int) -> list[Message]:
    """BlueConnect with consecutive ranks on each server and one ring per GPU index."""
    check(ranks, size)
    if gpus_per_server < 1 or ranks % gpus_per_server:
        raise ValueError("gpus_per_server must be positive and divide ranks")
    messages: list[Message] = []
    # Days packs the physical and participating widths into the channel.
    channel = (gpus_per_server << 16) + gpus_per_server
    plan = _Exchanges(messages, ranks, channel)
    blocks = split(range(size), gpus_per_server)
    servers = [range(i, i + gpus_per_server) for i in range(0, ranks, gpus_per_server)]
    for server in servers:
        plan.ring(server, blocks, reduce=True, first=-1)
    for gpu, data in enumerate(blocks):
        peers = range(gpu, ranks, gpus_per_server)
        slices = split(data, len(peers))
        plan.ring(peers, slices, reduce=True, first=-1)
        plan.ring(peers, slices, reduce=False)
    for server in servers:
        plan.ring(server, blocks, reduce=False)
    return rank_order(messages)


def halving_doubling_all_reduce(ranks: int, size: int) -> list[Message]:
    """Rabenseifner's recursive halving and doubling for power-of-two ranks."""
    check(ranks, size)
    if ranks & (ranks - 1):
        raise ValueError("ranks must be a power of two")
    messages: list[Message] = []
    plan = _Exchanges(messages, ranks)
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
    return rank_order(messages)
