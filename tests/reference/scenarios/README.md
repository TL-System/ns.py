# Scenarios for comparison with Days

Each `<name>.toml` describes a small scenario of Days. The folder `<name>/` holds its packet records
in the same format as the [Days recordings](../days/). ns.py wrote these files, and **Days writes the
same three files** (`departures.csv`, `arrivals.csv` and `packets.csv`) from the same TOML, byte for
byte, for all 33 scenarios.

All 33 run on Days `8224be43c`. The 30 that do not combine adaptive routing with PFC also run on
`f5a4c4fc3`. `selective_backoff` and `tcp_lost_again` also run on the older `c2ea0aa7f`.

[`test_replay.py`](test_replay.py) runs every scenario and compares it with its records. It also
runs a scenario of Days without a new protocol through the same code, and compares that with the
records of Days.
[`replay.py`](replay.py) reads the TOML and writes the records again:

```sh
uv run --locked python -m tests.reference.scenarios.replay
```

## What to know for a comparison

- Days numbers the flows in the order of their settings. No scenario has two flows that differ only in
  a new table, so the numbers do not depend on where Days sorts it.
- Days derives a seed for each flow from all its settings. `<name>.json` lists these **flow seeds**, one
  per flow in the order of the flow IDs. ns.py makes the hash keys for PLB, spraying and BBR from them,
  together with the endpoints and the seed of the scenario, as Days does. If you change a flow, take its
  new seed from Days. A scenario without the file needs no seed, and ns.py then takes the flow ID.
- With `cc_algorithm = "BBR"`, a flow waits for the next departure with an event in the phase of the
  timers. It takes a number of the host for its order, and one packet ID when the flow starts, after
  the IDs of its first packets.
- With `[collective.rendezvous]`, every clear-to-send, every chunk and every time to empty a buffer has
  a flow number, as Days has decided: first the messages inside a server, then the clear-to-send
  messages, the chunks and the times to empty a buffer, each by the number of the chunk and then by the
  connection. The connections go by their first message. The time to empty a buffer takes a packet ID
  and a timer of the receiver when it starts, and neither if it would end after the run. In the ECMP
  hash these three count as phases 6, 7 and 8 of the collective, with channel 0, the connection as the
  rank and the chunk as the step.
- With `policy = "Adaptive"`, switches choose the route of each packet link by link, including
  ACKs, NACKs and CNPs. A dropped packet has the links up to the output that dropped it. A node in the
  records is then a whole switch, not one of its outputs. When two outputs of a switch finish in the
  same nanosecond, the one that started first comes first.
- A scenario must run until every packet that left its host has arrived. The records of a packet that
  is still on a link at the end would be incomplete. A packet that never left its host is listed.
- With `[switch.trim]`, the row of `arrivals.csv` says `trimmed` where a switch trims a packet and keeps
  it, and where a trimmed packet reaches its receiver. A trimmed packet at a later switch is
  `admitted`. `packets.csv` has the size before trimming. The NACK has the kind `roce_selective_nack`.
- A TCP ACK that reports SACK blocks has the kind `tcp_sack_ack`, and the ACK of NSCC `roce_nscc_ack`.

| Scenario | Table | What happens |
| --- | --- | --- |
| `plb_fat_tree` | `[flow.traffic.swift.plb]` | Two flows share an uplink. Both move, and Go-back-N takes the overtaken frames for lost. |
| `plb_short_queue` | the same | A rail fabric with short queues: losses, NACKs, timeouts, and repeats that carry the new label. |
| `plb_slow_receiver` | the same | Resource NACKs, which are in no round, and a target that depends on the window. |
| `sack_incast` | `sack = true` in `[flow.traffic.tcp]` | Reno, CUBIC and DCTCP lose bursts of packets at one link. ACKs carry up to three blocks, and two timers expire. |
| `sack_marks` | the same | Three DCTCP flows: marks and losses, once in the same window of data, and timeouts in and outside a recovery. |
| `sack_timeouts` | the same | A queue of two packets loses a segment that was sent again, so its timer expires in the recovery. |
| `tcp_lost_again` | none | Six plain TCP flows at a queue of four. Segments that were sent again are lost: in a fast recovery, below the recovery point of an earlier timeout, and twice in a row. |
| `bbr_states` | `cc_algorithm = "BBR"` with `sack = true` | One flow over a slow path goes through every state. ProbeRTT comes after 10 s. |
| `bbr_shared` | the same, two flows with `initial_rtt_ns` | Four flows lose packets at one link. Loss ends their start, and some wait for a timeout. |
| `bbr_cubic` | the same | BBR beside CUBIC with SACK at one link. |
| `bbr_probe_loss` | the same | Losses end probes at a slow uplink. The window falls below what is in flight, so the packet waits for ACKs before it is sent again. |
| `cts_ring` | `[collective.rendezvous]` | A ring all-reduce with two buffers per connection and three chunks per step. |
| `cts_late_receiver` | the same | The receiver enters 50 µs late and needs 3 µs to empty a buffer. |
| `cts_losses` | the same | An all-to-all over RoCE drops data and clear-to-send messages. |
| `cts_fat_tree` | the same, `policy = "FatTreeEcmp"` | On a fat tree, the double tree and ring start together. `issue_ordinal` puts the tree first. Each ring source names its next peer in `sinks`. The hash picks the path of each clear-to-send and chunk. |
| `adaptive_rail` | `[routing] policy = "Adaptive"` | Three flows choose among four slow uplinks with short queues. The chosen queue drops packets while others have room. |
| `adaptive_fat_tree` | the same | Six flows start together and choose on two levels of a fat tree. TCP and RoCE replies share the queues. |
| `adaptive_classes` | the same | Two DRR classes and ECN: the load counts both classes. |
| `adaptive_pfc` | `policy = "Adaptive"` and `[link.pfc]` | Two outputs of the last leaf ask the same spine to pause. A RESUME wakes link 39 at 8,166 ns. |
| `l1_all_classes_tcp` | Adaptive routing, PFC, DRR and TCP with SACK | PFC covers all eight priorities. At 21,737 ns switch 29 finishes packet 1633 on link 70 before packet 2139 on link 69. |
| `l1_all_classes_roce` | Adaptive routing, PFC, DRR and selective RoCE | At 19,899 ns switch 27 finishes packet 2919 on link 62 before packet 1522 on link 61. |
| `selective_backoff` | `recovery = "selective"` in `[flow.traffic.roce]` | The first ACK takes 240,978 ns. The sender repeats its one frame at 30, 90 and 210 µs. |
| `trim_incast` | `[switch.trim]` | Four senders, one queue of three packets at the last switch, and little room for headers, so timeouts repair the rest. One tail of 40 bytes keeps its size. |
| `trim_spray` | the same | Feedback spraying over slow uplinks with marks: trims at the first switch block entropy values. |
| `trim_classes` | the same, `ecn_mark = "departure"` | Two DRR classes. TCP and Go-back-N RoCE lose packets, selective RoCE has them trimmed, and all replies go first. |
| `ecn_departure` | `ecn_mark = "departure"` in `[switch]` | DCTCP, DCQCN and selective RoCE share a queue with a ramp of marks. |
| `falcon_incast` | `[flow.traffic.falcon]` | Four flows over a short queue. Losses are found by RACK, by a probe, by distance and by timeouts. |
| `falcon_slow_receiver` | the same | A receive buffer that is read slowly refuses packets, and a small window at the receiver drops some. One flow has a window below one packet. |
| `falcon_plb` | `[flow.traffic.falcon.plb]` | Three flows of one edge switch of a fat tree, two of which move. |
| `falcon_alltoall` | `[collective.traffic.falcon]` | An all-to-all whose steps wait for each other, and one more flow, over a short queue. |
| `nscc_trim` | `[flow.traffic.nscc]` | Seven flows to one host with trimming and marks at departure. Quick adapt sets some windows, and trimmed packets lower the base round trip. |
| `nscc_drops` | the same | Slow uplinks without trimming: timeouts, ACKs for packets that were taken for lost, and quick adapt after a long delay. |
| `nscc_allreduce` | `[collective.traffic.nscc]` | A ring all-reduce. The controller of each step starts when the step does. |
