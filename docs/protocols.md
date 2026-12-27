# Protocols

This page lists the protocols that ns.py shares with Days, a simulator written
in Rust by the same author, and where to find each in Python. Large parts of
ns.py are ported from Days. With the same scenario, both write the same
packet records byte for byte. [Comparing packet traces with Days](exact.md)
says how to check that yourself.

## Queues and schedulers

| Protocol | In ns.py | Read more |
| --- | --- | --- |
| FIFO with tail drop | `FIFOServer`, `Port` | [Scheduling](model_notes.md#scheduling-choices) |
| Static priority | `SPServer` | [Scheduling](model_notes.md#scheduling-choices) |
| Deficit round robin | `DRRServer` | [Scheduling](model_notes.md#scheduling-choices) |
| Weighted round robin | `WRRServer` | [Scheduling](model_notes.md#scheduling-choices) |
| Weighted fair queueing | `WFQServer` | [Scheduling](model_notes.md#scheduling-choices) |
| ECN marking, step or ramp | `ECNRamp` | [ECN](model_notes.md#ecn) |

## Link control

| Protocol | In ns.py | Read more |
| --- | --- | --- |
| Priority flow control (PFC) | `PFC` | [Priority flow control](model_notes.md#priority-flow-control) |
| Hop-by-hop credits | `Credit` | [Link credits](model_notes.md#link-credits) |

## Sources and transport

| Protocol | In ns.py | Read more |
| --- | --- | --- |
| Constant rate | `ConstantSource` | [Sources](model_notes.md#red-shaping-sources-and-real-traffic) |
| Token bucket | `DCQCNSource` paces its packets with one. To shape any traffic, use `TokenBucketShaper`. | [DCQCN](model_notes.md#dcqcn) |
| TCP Reno and NewReno | `TCPPacketGenerator` with `TCPReno` | [TCP timing](tcp_timing.md) |
| TCP CUBIC | `TCPPacketGenerator` with `TCPCubic` | [Congestion control](model_notes.md#congestion-control-and-transport) |
| DCTCP | `TCPPacketGenerator` with `DCTCP` | [Congestion control](model_notes.md#congestion-control-and-transport) |
| RoCE, Go-back-N | `RoCEPacketGenerator` | [Go-back-N](model_notes.md#roce-go-back-n) |
| RoCE, selective recovery | `SelectiveRoCE` | [Selective recovery](model_notes.md#roce-selective-recovery) |
| DCQCN | `DCQCN` with a RoCE sender, or `DCQCNSource` | [DCQCN](model_notes.md#dcqcn) |
| HPCC | `RoCEPacketGenerator` with `HPCC` | [HPCC](model_notes.md#hpcc) |
| Swift | `SwiftRoCE` with `Swift` | [Swift](model_notes.md#swift) |

## Routing

| Protocol | In ns.py | Read more |
| --- | --- | --- |
| Shortest paths | `routing.shortest_path` | [Topologies and routes](model_notes.md#topologies-and-routes) |
| ECMP on fat trees | `routing.fat_tree_ecmp` | [Topologies and routes](model_notes.md#topologies-and-routes) |
| ECMP on rail fabrics | `rail.ECMP` | [Rail ECMP](model_notes.md#rail-ecmp) |
| Per-packet spraying | `Network.spray` with `random`, `permute`, `ecmp` or `feedback` | [Spraying](model_notes.md#per-packet-spraying) |

## Collectives

Each function returns the messages of one collective. `Collective` runs them
over TCP or RoCE, and times the messages inside a server with NVLink if you give it
one. Without NVLink, `reduce=` of `nvls_all_reduce` is ignored.

| Protocol | In ns.py | Read more |
| --- | --- | --- |
| Ring AllReduce | `ring_all_reduce` | [Collectives](model_notes.md#collective-transfers) |
| AllGather | `ring_all_gather` | [Collectives](model_notes.md#collective-transfers) |
| ReduceScatter | `ring_reduce_scatter` | [Collectives](model_notes.md#collective-transfers) |
| Broadcast | `ring_broadcast` | [Collectives](model_notes.md#collective-transfers) |
| Send and receive | `send_recv` | [Collectives](model_notes.md#collective-transfers) |
| AllToAll | `all_to_all` | [Collectives](model_notes.md#collective-transfers) |
| Seeded AllToAll for experts | `expert_all_to_all` | [Collectives](model_notes.md#collective-transfers) |
| Double binary tree AllReduce | `double_tree_all_reduce` | [Collectives](model_notes.md#collective-transfers) |
| Halving-doubling AllReduce | `halving_doubling_all_reduce` | [Collectives](model_notes.md#collective-transfers) |
| Hierarchical AllReduce | `hierarchical_all_reduce` | [NVLink](model_notes.md#nvlink-on-a-rail-fabric) |
| NVLS AllReduce | `nvls_all_reduce` | [NVLink](model_notes.md#nvlink-on-a-rail-fabric) |
| NVLink delay | `NVLink` | [NVLink](model_notes.md#nvlink-on-a-rail-fabric) |

## Only in ns.py

These have no counterpart in Days, so their results cannot be compared with it:
`VirtualClockServer`, `REDPort`, `TokenBucketShaper`,
`TwoRateTokenBucketShaper`, `TrTCM`, random packet sizes and intervals with
`DistPacketGenerator`, traces with `TracePacketGenerator`, random loss or delay on
a `Wire`, `leaf_spine.build`, round-robin spraying with `routing.spray`, flow
hashing with `routing.ecmp` and the [socket proxies](proxies.md). Only ns.py can
also [share one buffer among several stages](model_notes.md#scheduling-choices)
with `zero_downstream_buffer`, which builds a complex element from simple ones.
