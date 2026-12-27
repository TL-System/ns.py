"""One message and the byte ranges used by collective schedules."""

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
    """Work per rank when a whole ring runs on one server."""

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
    """

    all_to_all: bool = False
    reduction: float | None = None
    ring: Ring | None = None


def rank_order(messages: list[Message]) -> list[Message]:
    """Number stages as in Days, keeping each sender's steps in order."""
    messages.sort(key=lambda m: (not m.reduce, m.channel, m.src))
    ids = {m.id: i for i, m in enumerate(messages)}
    for i, m in enumerate(messages):
        messages[i] = replace(m, id=i, after=tuple(ids[p] for p in m.after))
    return messages


def check(ranks: int, size: int) -> None:
    if ranks < 1:
        raise ValueError("ranks must be positive")
    if size < 0:
        raise ValueError("size must be nonnegative")


def split(data: range, count: int) -> list[range]:
    """Split a contiguous byte range, leaving any remainder in the last part."""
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
    """Append a nonempty transfer and return the ids a successor must wait for."""
    if not data:
        return ()
    i = len(messages)
    messages.append(Message(i, src, dst, len(data), after, data.start, reduce, channel))
    return (i,)
