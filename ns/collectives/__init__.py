"""Collective schedules in rank order. Sizes and offsets are in bytes.

Pass the whole vector size, including for AllGather and ReduceScatter.
Reductions assume an associative, commutative operation. A single rank or
an empty vector needs no traffic.
"""

from .direct import all_to_all, expert_all_to_all, send_recv
from .exchange import (
    halving_doubling_all_reduce,
    hierarchical_all_reduce,
    ring_all_gather,
    ring_all_reduce,
    ring_broadcast,
    ring_reduce_scatter,
)
from .message import Message
from .tree import double_tree_all_reduce, nvls_all_reduce

__all__ = [
    "Message",
    "all_to_all",
    "double_tree_all_reduce",
    "expert_all_to_all",
    "halving_doubling_all_reduce",
    "hierarchical_all_reduce",
    "nvls_all_reduce",
    "ring_all_gather",
    "ring_all_reduce",
    "ring_broadcast",
    "ring_reduce_scatter",
    "send_recv",
]
