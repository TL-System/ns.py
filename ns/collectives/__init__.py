"""Collective schedules in rank order. Sizes and offsets are in bytes.

A collective is a data exchange that a whole group of processes takes part in,
such as adding up one vector that each of them holds. It is the main traffic of
distributed training. Each member of the group is a "rank", numbered from 0. A
schedule spells a collective out as a list of point-to-point messages, each
with the messages that it has to wait for. No tensor values are computed: only
the sizes of the messages and their order affect the timing.

The modules, in the order to read them:

- `message`: one `Message`, the list type `Schedule` and the helpers that the
  algorithms share.
- `exchange`: algorithms in which the ranks pass blocks among themselves.
  `ring_reduce_scatter`, `ring_all_gather`, `ring_all_reduce`,
  `ring_broadcast`, `hierarchical_all_reduce` and
  `halving_doubling_all_reduce`.
- `tree`: algorithms that reduce toward a root and broadcast back down.
  `double_tree_all_reduce` and `nvls_all_reduce`.
- `direct`: messages that need not wait for one another. `send_recv`,
  `all_to_all` and `expert_all_to_all`.
- `runner`: `Collective` turns a schedule into flows on a `Network`.
- `nvlink`: `NVLink` times the messages that stay inside one server.
- `rendezvous`: `RendezvousCollective` makes senders wait for a free buffer of the receiver.

The words used for what a collective achieves:

- Reduce: combine the vectors of the ranks element by element, for example by
  adding them.
- AllReduce: every rank ends with the reduced vector.
- ReduceScatter: every rank ends with one reduced block of the vector.
- AllGather: each rank starts with one block and ends with all of them.
- Broadcast: one rank, the root, sends its vector to all the others.
- All-to-all: every rank sends a separate block to every other rank.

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
