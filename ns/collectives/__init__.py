"""Collective schedules in rank order. Sizes and offsets are in bytes.

Pass the whole vector size, including for AllGather and ReduceScatter.
Reductions assume an associative, commutative operation. A single rank or
an empty vector needs no traffic.
"""

from .exchange import (
    halving_doubling_all_reduce,
    hierarchical_all_reduce,
    ring_all_gather,
    ring_all_reduce,
    ring_broadcast,
    ring_reduce_scatter,
)
from .message import Message

__all__ = [
    "Message",
    "halving_doubling_all_reduce",
    "hierarchical_all_reduce",
    "ring_all_gather",
    "ring_all_reduce",
    "ring_broadcast",
    "ring_reduce_scatter",
]
