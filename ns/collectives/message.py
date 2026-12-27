"""One message and the byte ranges used by collective schedules.

A schedule is a list of `Message` objects. Nothing in it says when a message is
sent in seconds. It only says which other messages must be complete first, and
the simulated network decides the rest. Each algorithm thus builds its whole
list before the simulation starts.

A tiny example. Two ranks each hold a 4-byte vector, and both want the sum:

    Message(id=0, src=1, dst=0, size=4, after=(), reduce=True)
    Message(id=1, src=0, dst=1, size=4, after=(0,))

Message 0 waits for nothing: rank 1 sends its vector at once, and rank 0 adds
it to its own. Message 1 carries the sum back. Its `after=(0,)` holds it until
rank 0 has received all of message 0. It does not reduce: rank 1 replaces its
vector with what arrives.

The helpers below the two classes are shared by the algorithms: they check the
arguments, split a vector into blocks, append a message and number the list.
"""

from dataclasses import dataclass, replace
from itertools import pairwise
from typing import NamedTuple


@dataclass(frozen=True, slots=True)
class Message:
    """Transfer bytes [offset, offset + size) once all ids in after complete.

    The id is the index in the schedule, independent of execution order.
    As in Days, src must see the last ACK of a previous send and receive
    the last byte of an incoming transfer. The receiver combines the bytes
    with its own when reduce is true, otherwise it stores them.

    Parameters
    ----------
    id: int
        the index of this message in the schedule.
    src, dst: int
        the sending and the receiving rank.
    size: int
        the number of bytes to carry.
    after: tuple of int
        the ids of the messages that must be complete first. Each one is a
        message that `src` sends or receives. Empty: no message to wait for.
    offset: int
        the first byte carried, counted from the start of the vector. In an
        all-to-all it is counted within the buffer of this pair of ranks.
        Defaults to 0.
    reduce: bool
        whether `dst` adds the bytes to its own copy. Defaults to False.
    channel: int
        a label for messages that belong together: the number of a ring or a
        tree, or `ranks` plus the number of an NVLS stripe. (A stripe is a
        part of the vector that takes its own way.) The hierarchical
        AllReduce puts one value on all its messages. Defaults to 0.
    """

    id: int
    src: int
    dst: int
    size: int
    after: tuple[int, ...]
    offset: int = 0
    reduce: bool = False
    channel: int = 0


class Ring(NamedTuple):
    """Work per rank when a whole ring runs on one server.

    NVLink (see `nvlink.py`) then times the ring as a whole, from these three
    numbers, and not message by message.
    """

    steps: int
    channels: int
    bytes_per_channel: int  # Sent in one step on one channel.


@dataclass(eq=False, repr=False)
class Schedule(list[Message]):
    """A message list with the information NVLink needs to time the collective.

    The messages alone do not say which sends share a port or when a
    reduction takes place. Keep these settings on the list as a whole.

    `all_to_all` is true when a rank's local sends share its port at once.
    `reduction` is the NVLS head's reduction time in seconds per stripe.
    Zero still includes serialization of the result. None means no NVLS.
    `ring` gives the step count, concurrent channel count and bytes per
    channel per step for a single-server ring. Other algorithms leave it None.

    A schedule is still a list, so it can be read like one. A copy made with
    `list(...)` or a slice is a plain list and loses these settings.
    """

    all_to_all: bool = False
    reduction: float | None = None
    ring: Ring | None = None


def rank_order[M: list[Message]](messages: M) -> M:
    """Number stages as in Days, keeping each sender's steps in order.

    A "stage" is what Days calls one message of a collective. Reductions come
    first. Within them, and within the rest, messages are ordered by channel
    and then by sender. The list is changed in place and returned.
    """

    # The sort is stable: messages with equal keys keep the order in which the
    # algorithm appended them, which is each sender's order in time.
    messages.sort(key=lambda m: (not m.reduce, m.channel, m.src))

    # An id is the index in the list, so renumber, `after` included.
    ids = {m.id: i for i, m in enumerate(messages)}
    for i, m in enumerate(messages):
        messages[i] = replace(m, id=i, after=tuple(ids[p] for p in m.after))

    return messages


def check(ranks: int, size: int) -> None:
    """Reject a group without ranks and a negative vector size."""
    if ranks < 1:
        raise ValueError("ranks must be positive")
    if size < 0:
        raise ValueError("size must be nonnegative")


def split(data: range, count: int) -> list[range]:
    """Split a contiguous byte range, leaving any remainder in the last part.

    For example, 10 bytes in 3 parts are 3, 3 and 4 bytes long.
    """

    # The starts are equally spaced. The last part runs to the end of the data.
    width = len(data) // count
    starts = [data.start + i * width for i in range(count)]
    return [range(a, b) for a, b in pairwise([*starts, data.stop])]


def send(
    messages: list[Message],
    src: int,
    dst: int,
    data: range,
    after: tuple[int, ...] = (),
    *,
    reduce: bool = False,
    channel: int = 0,
) -> tuple[int, ...]:
    """Append a nonempty transfer and return the ids a successor must wait for.

    `data` is the range of bytes to carry. For an empty range nothing is
    appended and the result is empty.
    """
    if not data:
        return ()

    # The id of a new message is its place at the end of the list.
    i = len(messages)
    messages.append(Message(i, src, dst, len(data), after, data.start, reduce, channel))
    return (i,)
