"""One message and the byte ranges used by collective schedules."""

from dataclasses import dataclass
from itertools import pairwise


@dataclass(frozen=True, slots=True)
class Message:
    """Transfer bytes [offset, offset + size) once all ids in after complete.

    The id is the index in the schedule. The receiver combines the bytes
    with its own when reduce is true, otherwise it stores the incoming data.
    """

    id: int
    src: int
    dst: int
    size: int
    after: tuple[int, ...]
    offset: int = 0
    reduce: bool = False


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
) -> tuple[int, ...]:
    """Append a nonempty transfer and return the ids a successor must wait for."""
    if not data:
        return ()
    index = len(messages)
    messages.append(Message(index, src, dst, len(data), after, data.start, reduce))
    return (index,)
