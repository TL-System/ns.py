"""Days uses SplitMix64 for both expert routing and packet spraying."""

from collections.abc import Iterator
from itertools import count

_STEP = 0x9E3779B97F4A7C15
_MASK = (1 << 64) - 1


def mix(*words: int) -> int:
    """XOR each word into the previous draw, then apply SplitMix64."""
    value = 0
    for word in words:
        value = ((value ^ word) + _STEP) & _MASK
        value = (value ^ (value >> 30)) * 0xBF58476D1CE4E5B9 & _MASK
        value = (value ^ (value >> 27)) * 0x94D049BB133111EB & _MASK
        value ^= value >> 31
    return value


def stream(seed: int) -> Iterator[int]:
    """Advance the state by one fixed step between draws."""
    return map(mix, count(seed, _STEP))
