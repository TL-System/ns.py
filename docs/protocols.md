# Protocols

This page lists the protocols that ns.py shares with Days, a simulator written
in Rust by the same author, and where to find each in Python. Large parts of
ns.py are ported from Days. With the same scenario, both write the same
packet records byte for byte. [Comparing packet traces with Days](exact.md)
says how to check that yourself.

## Queues and schedulers

| Protocol | In ns.py | Example | Read more |
| --- | --- | --- | --- |
| FIFO with tail drop | `FIFOServer`, `Port` | [`overloaded_switch.py`](../examples/overloaded_switch.py), [`constant_rate.py`](../examples/constant_rate.py) | [Scheduling](model_notes.md#scheduling-choices) |
| Static priority | `SPServer` | [`static_priority.py`](../examples/static_priority.py) | [Scheduling](model_notes.md#scheduling-choices) |
| Deficit round robin | `DRRServer` | [`drr.py`](../examples/drr.py) | [Scheduling](model_notes.md#scheduling-choices) |
| Weighted round robin | `WRRServer` | [`wrr.py`](../examples/wrr.py) | [Scheduling](model_notes.md#scheduling-choices) |
| Weighted fair queueing | `WFQServer` | [`wfq.py`](../examples/wfq.py) | [Scheduling](model_notes.md#scheduling-choices) |
| ECN marking, step or ramp | `ECNRamp` | [`ecn.py`](../examples/ecn.py) | [ECN](model_notes.md#ecn) |

## Link control

| Protocol | In ns.py | Example | Read more |
| --- | --- | --- | --- |
| Priority flow control (PFC) | `PFC` | [`pfc.py`](../examples/pfc.py) | [Priority flow control](model_notes.md#priority-flow-control) |
| Hop-by-hop credits | `Credit` | [`credits.py`](../examples/credits.py) | [Link credits](model_notes.md#link-credits) |

## Sources and transport

| Protocol | In ns.py | Example | Read more |
| --- | --- | --- | --- |
| Constant rate | `ConstantSource` | [`constant_rate.py`](../examples/constant_rate.py) | [Sources](model_notes.md#red-shaping-sources-and-real-traffic) |
| Token bucket | `DCQCNSource` paces its packets with one. To shape any traffic, use `TokenBucketShaper`. | [`dcqcn_source.py`](../examples/dcqcn_source.py), [`token_bucket.py`](../examples/token_bucket.py) | [DCQCN](model_notes.md#dcqcn) |
| TCP Reno and NewReno | `TCPPacketGenerator` with `TCPReno` | [`tcp.py`](../examples/tcp.py) | [TCP timing](tcp_timing.md) |
| TCP CUBIC | `TCPPacketGenerator` with `TCPCubic` | [`cubic.py`](../examples/cubic.py) | [Congestion control](model_notes.md#congestion-control-and-transport) |
| DCTCP | `TCPPacketGenerator` with `DCTCP` | [`dctcp.py`](../examples/dctcp.py) | [Congestion control](model_notes.md#congestion-control-and-transport) |
| RoCE, Go-back-N | `RoCEPacketGenerator` | [`roce.py`](../examples/roce.py) | [Go-back-N](model_notes.md#roce-go-back-n) |
| RoCE, selective recovery | `SelectiveRoCE` | [`selective_roce.py`](../examples/selective_roce.py) | [Selective recovery](model_notes.md#roce-selective-recovery) |
| DCQCN | `DCQCN` with a RoCE sender, or `DCQCNSource` | [`dcqcn.py`](../examples/dcqcn.py), [`dcqcn_source.py`](../examples/dcqcn_source.py) | [DCQCN](model_notes.md#dcqcn) |
| HPCC | `RoCEPacketGenerator` with `HPCC` | [`hpcc.py`](../examples/hpcc.py) | [HPCC](model_notes.md#hpcc) |
| Swift | `SwiftRoCE` with `Swift` | [`swift.py`](../examples/swift.py) | [Swift](model_notes.md#swift) |

## Routing

| Protocol | In ns.py | Example | Read more |
| --- | --- | --- | --- |
| Shortest paths | `routing.shortest_path` | [`shortest_path.py`](../examples/shortest_path.py) | [Topologies and routes](model_notes.md#topologies-and-routes) |
| ECMP on fat trees | `routing.fat_tree_ecmp` | [`fat_tree_ecmp.py`](../examples/fat_tree_ecmp.py) | [Topologies and routes](model_notes.md#topologies-and-routes) |
| ECMP on rail fabrics | `rail.ECMP` | [`rail_ecmp.py`](../examples/rail_ecmp.py) | [Rail ECMP](model_notes.md#rail-ecmp) |
| Per-packet spraying | `Network.spray` with `random`, `permute`, `ecmp` or `feedback` | [`spraying.py`](../examples/spraying.py) | [Spraying](model_notes.md#per-packet-spraying) |

## Collectives

Each function returns the messages of one collective. `Collective` runs them
over TCP or RoCE, and times the messages inside a server with NVLink if you give it
one. Without NVLink, `reduce=` of `nvls_all_reduce` is ignored.

| Protocol | In ns.py | Example | Read more |
| --- | --- | --- | --- |
| Ring AllReduce | `ring_all_reduce` | [`allreduce.py`](../examples/allreduce.py) | [Collectives](model_notes.md#collective-transfers) |
| AllGather | `ring_all_gather` | [`all_gather.py`](../examples/collectives/all_gather.py) | [Collectives](model_notes.md#collective-transfers) |
| ReduceScatter | `ring_reduce_scatter` | [`reduce_scatter.py`](../examples/collectives/reduce_scatter.py) | [Collectives](model_notes.md#collective-transfers) |
| Broadcast | `ring_broadcast` | [`broadcast.py`](../examples/collectives/broadcast.py) | [Collectives](model_notes.md#collective-transfers) |
| Send and receive | `send_recv` | [`send_recv.py`](../examples/collectives/send_recv.py) | [Collectives](model_notes.md#collective-transfers) |
| AllToAll | `all_to_all` | [`all_to_all.py`](../examples/collectives/all_to_all.py) | [Collectives](model_notes.md#collective-transfers) |
| Seeded AllToAll for experts | `expert_all_to_all` | [`expert_all_to_all.py`](../examples/collectives/expert_all_to_all.py) | [Collectives](model_notes.md#collective-transfers) |
| Double binary tree AllReduce | `double_tree_all_reduce` | [`double_tree.py`](../examples/collectives/double_tree.py) | [Collectives](model_notes.md#collective-transfers) |
| Halving-doubling AllReduce | `halving_doubling_all_reduce` | [`halving_doubling.py`](../examples/collectives/halving_doubling.py) | [Collectives](model_notes.md#collective-transfers) |
| Hierarchical AllReduce | `hierarchical_all_reduce` | [`hierarchical.py`](../examples/collectives/hierarchical.py) | [NVLink](model_notes.md#nvlink-on-a-rail-fabric) |
| NVLS AllReduce | `nvls_all_reduce` | [`nvls.py`](../examples/collectives/nvls.py) | [NVLink](model_notes.md#nvlink-on-a-rail-fabric) |
| NVLink delay | `NVLink` | [`nvlink.py`](../examples/collectives/nvlink.py) | [NVLink](model_notes.md#nvlink-on-a-rail-fabric) |

## Only in ns.py

These have no counterpart in Days, so their results cannot be compared with it.

| Feature | In ns.py | Example |
| --- | --- | --- |
| Virtual Clock | `VirtualClockServer` | [`virtual_clock.py`](../examples/virtual_clock.py) |
| Random early detection (RED) | `REDPort` | [`red_wfq.py`](../examples/red_wfq.py) |
| Token bucket shaper | `TokenBucketShaper` | [`token_bucket.py`](../examples/token_bucket.py) |
| Two rate token bucket shaper | `TwoRateTokenBucketShaper` | [`two_rate_token_bucket.py`](../examples/two_rate_token_bucket.py) |
| Two rate three color marker | `TrTCM` | [`trtcm.py`](../examples/trtcm.py) |
| Random packet sizes and intervals | `DistPacketGenerator` | [`mm1.py`](../examples/mm1.py) |
| Bursty arrivals (BMAP) | `BMAP_generator` | [`bursty_traffic_generation.py`](../examples/bursty_traffic_generation.py) |
| Packet traces | `TracePacketGenerator` | [`trace.py`](../examples/trace.py) |
| Random loss or delay on a link | `Wire` | [`lossy_wire.py`](../examples/lossy_wire.py) |
| Leaf-spine networks, ECMP by flow hash | `leaf_spine.build`, `routing.ecmp` | [`flow_ecmp.py`](../examples/flow_ecmp.py) |
| Round-robin spraying | `routing.spray` | [`round_robin_spraying.py`](../examples/round_robin_spraying.py) |
| [One buffer shared by several stages](model_notes.md#scheduling-choices) | `zero_downstream_buffer` | [`red_wfq.py`](../examples/red_wfq.py), [`two_level_drr.py`](../examples/two_level_drr.py) |
| [Real clients and servers](proxies.md) | `ProxyPacketGenerator`, `ProxySink` | [`real_traffic/`](../examples/real_traffic/) |
