"""Rank-local exchanges in rings and recursive halving and doubling.

In these algorithms the ranks work in steps. In one step a rank sends at most
one block to a peer and receives at most one. "Rank-local" means that there is
no barrier: a rank starts its next step when its own last send and its own last
receipt are complete, even if other ranks are still busy.

A ring puts the ranks in a circle, 0 -> 1 -> 2 -> ... -> 0, and every rank
sends only to the next one. All algorithms here but halving and doubling are
made of rings.
"""

from collections.abc import Iterable, Sequence

from .message import Message, Ring, Schedule, check, rank_order, send, split

type Transfer = tuple[int, int, range]  # sender, receiver, byte range
type Channels = Sequence[Sequence[int]]


def _orders(ranks: int, channels: Channels | None) -> Channels:
    """Return the ring orders, by default the single ring 0, 1, ..., ranks - 1.

    Each "channel" is one ring, given as the ranks in the order around the
    circle. Several channels run at the same time, each with its own part of
    the vector.
    """
    if channels is None:
        return [range(ranks)]
    if not channels or any(sorted(order) != list(range(ranks)) for order in channels):
        raise ValueError("each channel must be a permutation of the ranks")
    return channels


class _Exchanges:
    """Each rank waits for its previous send and receipt, across phases too.

    One object follows one channel: it remembers, for every rank, the ids that
    the rank's next send has to wait for.
    """

    def __init__(self, messages: list[Message], ranks: int, channel: int = 0) -> None:
        self.messages = messages
        self.channel = channel

        # By rank: the ids of its last send and of what it has received since.
        self.after: list[tuple[int, ...]] = [()] * ranks

    def step(self, transfers: Iterable[Transfer], *, reduce: bool) -> None:
        """Each rank can send once and receive once, in either order."""

        # Append all sends first. They depend on earlier steps only, so no rank
        # waits for a receipt of this same step.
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

        # Then add what each rank receives in this step. A separate loop, so
        # that the line above cannot overwrite a receipt.
        for m in sent:
            self.after[m.dst] += (m.id,)

    def ring(
        self, group: Sequence[int], blocks: list[range], *, reduce: bool, first: int = 0
    ) -> None:
        """Send the block `first` positions ahead, then forward each receipt.

        `group` lists the ranks in ring order, and `blocks` has one byte range
        per position. In the first step the rank at position i sends block
        i + first. In each later step it sends the block before the one it sent
        last, which is the one it has just received. Positions and blocks wrap
        around. There are len(group) - 1 steps.
        """
        n = len(group)
        for step in range(n - 1):
            transfers = [
                (src, group[(i + 1) % n], blocks[(i + first - step) % n])
                for i, src in enumerate(group)
            ]
            self.step(transfers, reduce=reduce)


def _rings(
    ranks: int, size: int, channels: Channels | None, *, scatter: bool, gather: bool
) -> Schedule:
    """Build a ring ReduceScatter, AllGather or, with both phases, AllReduce."""
    check(ranks, size)
    orders = _orders(ranks, channels)
    count = len(orders)

    # Explicit channels use Days' UniformFloor, interleaved within each rank.
    # UniformFloor means that all blocks have the same size, rounded down, and
    # that the bytes left over are not sent.
    if channels is not None:
        if 0 < size < ranks * count:
            raise ValueError("each channel needs at least one byte per rank")
        size -= size % (ranks * count)

    # Cut the vector into one part per rank and channel. The parts of rank 0
    # come first, one for each channel, then those of rank 1, and so on.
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

    # The channels do not wait for one another: each has its own dependencies.
    for channel, order in enumerate(orders):
        plan = _Exchanges(messages, ranks, channel)

        # The block at ring position i is the part of the rank that stands there.
        blocks = [parts[r * count + channel] for r in order]

        # Every rank starts the scatter with its own block.
        if scatter:
            plan.ring(order, blocks, reduce=True)

        # After a scatter, the block that a rank holds in full is the next
        # position's block, so the gather starts with that one.
        if gather:
            plan.ring(order, blocks, reduce=False, first=1 if scatter else 0)

    return rank_order(messages)


def ring_reduce_scatter(ranks: int, size: int, *, channels: Channels | None = None) -> Schedule:
    """As in Days, reduce each block onto its origin's predecessor in the ring.

    ReduceScatter leaves every rank with one block of the sum, a different one
    on each rank. The vector is cut into one block per rank. In every step a
    rank sends one block to the next rank, which adds it to its own copy. A
    block that has gone around this way holds the contributions of all ranks.

    With 3 ranks, blocks A, B, C and block r belonging to rank r:

                  0 -> 1    1 -> 2    2 -> 0
        step 1      A         B         C
        step 2      C         A         B

    Rank 0 now holds the sum of B, rank 1 of C and rank 2 of A. A rank starts
    with its own block, so the finished block ends one hop short of where it
    began, on the predecessor of its origin.

    Parameters
    ----------
    ranks: int
        the number of ranks.
    size: int
        the whole vector in bytes. The remainder of size // ranks is in the
        last block. Explicit channels drop it, see `ring_all_reduce`.
    channels: sequence of rank orders or None
        independent rings. Defaults to None: the one ring 0, 1, ..., ranks - 1.
    """
    return _rings(ranks, size, channels, scatter=True, gather=False)


def ring_all_gather(ranks: int, size: int, *, channels: Channels | None = None) -> Schedule:
    """Gather the full vector starting with block i on rank i (Thakur et al.).

    AllGather brings every block to every rank. Each rank first sends its own
    block to the next rank, and then keeps passing on the block that it has
    just received. After ranks - 1 steps all blocks have visited all ranks.

    With 3 ranks, blocks A, B, C on ranks 0, 1, 2:

                  0 -> 1    1 -> 2    2 -> 0
        step 1      A         B         C
        step 2      C         A         B

    The parameters are those of `ring_reduce_scatter`.
    """
    return _rings(ranks, size, channels, scatter=False, gather=True)


def ring_all_reduce(ranks: int, size: int, *, channels: Channels | None = None) -> Schedule:
    """Patarasuk and Yuan's ring with Days' remainder in the last block.

    AllReduce leaves the whole sum on every rank. It is a ReduceScatter, after
    which each block is complete on one rank, followed by an AllGather that
    brings the complete blocks to everyone. Each rank sends about twice the
    vector in total, however many ranks there are.

    With 3 ranks and blocks A, B, C:

                          0 -> 1    1 -> 2    2 -> 0
        reduce  step 1      A         B         C
        reduce  step 2      C         A         B
        gather  step 1      B         C         A
        gather  step 2      A         B         C

    Except in the first step, a send waits for two messages: the sender's
    previous send, as a rank sends one block at a time, and what the sender
    received in the previous step, which is the very block that it passes on
    now. This holds for the first gather step too: the block received in the
    last reduce step is complete, and the gather starts with it.

    Explicit channels are independent rank permutations. As in Days, each
    carries equal chunks of size // ranks // len(channels) bytes, and any
    remainder is not sent.

    The parameters are those of `ring_reduce_scatter`.
    """
    return _rings(ranks, size, channels, scatter=True, gather=True)


def ring_broadcast(
    ranks: int, size: int, root: int = 0, *, channels: Channels | None = None
) -> list[Message]:
    """Forward one stripe per ring from the root, stopping before it wraps.

    Broadcast copies the root's vector to all ranks. The root sends it to the
    next rank, which passes it on, and so on. The last rank before the root
    keeps it. With 4 ranks and root 1:

        1 -> 2 -> 3 -> 0

    A rank can only forward what it has, so each hop waits for the hop before
    it. The whole stripe moves at once: it is not cut into smaller pieces that
    could follow one another through the ring.

    With several channels, the vector is cut into one stripe per channel, and
    each stripe takes its own ring order. The root starts them all at once.

    Parameters
    ----------
    ranks: int
        the number of ranks.
    size: int
        the whole vector in bytes. The last stripe takes any remainder.
    root: int
        the rank that has the vector. Defaults to 0.
    channels: sequence of rank orders or None
        one ring order per stripe. Defaults to None: the one ring 0, 1, ...,
        ranks - 1.
    """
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

        # Walk ranks - 1 hops from the root. `after` is the previous hop, and
        # empty for the root's own send.
        after: tuple[int, ...] = ()
        for i in range(start, start + ranks - 1):
            src, dst = order[i % ranks], order[(i + 1) % ranks]
            after = send(messages, src, dst, data, after, channel=channel)

    return rank_order(messages)


def hierarchical_all_reduce(ranks: int, size: int, gpus_per_server: int) -> list[Message]:
    """BlueConnect with consecutive ranks on each server and one ring per GPU index.

    Links inside a server are much faster than the network between servers.
    This AllReduce therefore first adds up inside each server, so that less
    data has to cross the network, then adds up across the servers, and finally
    shares the result inside each server. All three phases are rings.

    With 4 ranks and 2 GPUs per server, ranks 0 and 1 are on one server and
    ranks 2 and 3 on another. The vector has the halves X and Y, one for each
    GPU index, and X0 and X1 are the halves of X:

        phase                        messages
        1. reduce in each server     0->1 Y    1->0 X    2->3 Y    3->2 X
        2. reduce across servers     0->2 X1   2->0 X0   1->3 Y1   3->1 Y0
           gather across servers     0->2 X0   2->0 X1   1->3 Y0   3->1 Y1
        3. gather in each server     0->1 X    1->0 Y    2->3 X    3->2 Y

    After phase 1, the first GPU of each server holds its server's sum of X and
    the second that of Y. Ranks with the same GPU index then run a ring among
    themselves on their half alone.

    Parameters
    ----------
    ranks: int
        the number of ranks, a multiple of `gpus_per_server`.
    size: int
        the whole vector in bytes.
    gpus_per_server: int
        how many consecutive ranks are on each server.
    """
    check(ranks, size)
    if gpus_per_server < 1 or ranks % gpus_per_server:
        raise ValueError("gpus_per_server must be positive and divide ranks")
    messages: list[Message] = []

    # Days packs the physical and participating widths into the channel: the
    # number of GPUs that a server has, times 65536, plus the number that take
    # part. Here the two are equal, and all messages carry the same value.
    channel = (gpus_per_server << 16) + gpus_per_server

    # One plan for all phases, so that a rank's first send of a phase waits for
    # its last send and receipt of the phase before.
    plan = _Exchanges(messages, ranks, channel)

    # One block per GPU index, and the ranks of each server.
    blocks = split(range(size), gpus_per_server)
    servers = [range(i, i + gpus_per_server) for i in range(0, ranks, gpus_per_server)]

    # Phase 1. Starting one block back (first=-1) ends the ring with block i on
    # the rank at position i.
    for server in servers:
        plan.ring(server, blocks, reduce=True, first=-1)

    # Phase 2. For each GPU index, a ReduceScatter and an AllGather of its block
    # across the servers, with one slice per server.
    for gpu, data in enumerate(blocks):
        peers = range(gpu, ranks, gpus_per_server)
        slices = split(data, len(peers))
        plan.ring(peers, slices, reduce=True, first=-1)
        plan.ring(peers, slices, reduce=False)

    # Phase 3. Each rank now has its own block in full, and passes it around.
    for server in servers:
        plan.ring(server, blocks, reduce=False)

    return rank_order(messages)


def halving_doubling_all_reduce(ranks: int, size: int) -> list[Message]:
    """Rabenseifner's recursive halving and doubling for power-of-two ranks.

    This AllReduce needs only 2 * log2(ranks) steps. In each step the ranks
    form pairs. In the first half of the algorithm, the two partners split the
    range that both are working on: each sends one half and adds the half it
    receives to the other. The range halves at every step, while the number of
    contributions in it doubles. The second half runs the same steps backwards
    and copies the finished ranges, which double until each rank has all.

    With 4 ranks and the vector in quarters q0 q1 q2 q3, the partner is rank
    XOR 1 (the rank with the lowest bit flipped), then rank XOR 2:

                      0 sends       1 sends       2 sends       3 sends
        step 1     1: q2 q3      0: q0 q1      3: q2 q3      2: q0 q1
        step 2     2: q1         3: q3         0: q0         1: q2
        step 3     2: q0         3: q2         0: q1         1: q3
        step 4     1: q0 q1      0: q2 q3      3: q0 q1      2: q2 q3

    ("1: q2 q3" means to rank 1, the quarters q2 and q3.) After step 2 ranks 0
    to 3 hold the sum of q0, q2, q1 and q3.

    Parameters
    ----------
    ranks: int
        the number of ranks, a power of two.
    size: int
        the whole vector in bytes.
    """
    check(ranks, size)
    if ranks & (ranks - 1):
        raise ValueError("ranks must be a power of two")
    messages: list[Message] = []
    plan = _Exchanges(messages, ranks)

    # The range each rank is working on, at first the whole vector. `rounds`
    # remembers who sent what in each step, for the way back.
    held = [range(size)] * ranks
    rounds: list[list[Transfer]] = []

    # One step per bit of the rank number. The partner differs in that bit.
    for bit in range(ranks.bit_length() - 1):
        distance = 1 << bit
        transfers: list[Transfer] = []
        for src in range(ranks):
            # Both partners hold the same range. The one whose bit is 0 keeps
            # the lower half, and each sends the half it does not keep.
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
