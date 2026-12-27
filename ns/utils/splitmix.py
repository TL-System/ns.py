"""Days uses SplitMix64 for both expert routing and packet spraying.

SplitMix64 is a small pseudo-random number generator with a 64-bit state. It
adds a fixed step to the state and then scrambles the bits. ns.py uses it where
it has to draw the same numbers as Days: to choose among routes (ECMP and packet
spraying), to decide on ECN marks, and in collective communication. A call to
`mix` depends only on the numbers given, not on what was drawn before elsewhere.
"""

from collections.abc import Iterator
from itertools import count

# The constants of SplitMix64: the state step, and a mask that keeps 64 bits, as
# Python integers would otherwise grow without limit.
_STEP = 0x9E3779B97F4A7C15
_MASK = (1 << 64) - 1


def mix(*words: int) -> int:
    """XOR each word into the previous draw, then apply SplitMix64.

    The result is a 64-bit number that depends on all the words and their order,
    such as a seed, a flow and a packet number.
    """
    value = 0
    for word in words:
        # Take in the word and advance the state.
        value = ((value ^ word) + _STEP) & _MASK

        # Scramble, so that close inputs give unrelated outputs.
        value = (value ^ (value >> 30)) * 0xBF58476D1CE4E5B9 & _MASK
        value = (value ^ (value >> 27)) * 0x94D049BB133111EB & _MASK
        value ^= value >> 31

    return value


def stream(seed: int) -> Iterator[int]:
    """Advance the state by one fixed step between draws.

    This gives an endless sequence of 64-bit numbers that starts from `seed`.
    """
    return map(mix, count(seed, _STEP))
