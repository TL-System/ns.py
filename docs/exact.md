# Comparing packet traces with Days

For one scenario, **exact** means all bytes of `departures.csv`, `arrivals.csv`
and `packets.csv` match a Days `--engine scalar --observe full` run. This
includes every packet ID, link, time, disposition and route, the order of
tied events, headers and line endings. The check excludes internal state and
protocol transition files.

## Run the check

From the repository root, run one of the [recorded references](../tests/reference/days/)
or check all eighteen cases with pytest. These commands work without a Days
installation.

```sh
uv run --locked python scripts/compare_days.py tests/reference/days/wfq
uv run --locked python scripts/compare_days.py tests/reference/days/reno
uv run --locked python scripts/compare_days.py tests/reference/days/cubic
uv run --locked python scripts/compare_days.py tests/reference/days/dctcp
uv run --locked python scripts/compare_days.py tests/reference/days/pfc
uv run --locked python scripts/compare_days.py tests/reference/days/roce_go_back_n
uv run --locked python scripts/compare_days.py tests/reference/days/roce_selective
uv run --locked python scripts/compare_days.py tests/reference/days/dcqcn
uv run --locked python scripts/compare_days.py tests/reference/days/hpcc
uv run --locked python scripts/compare_days.py tests/reference/days/swift
uv run --locked pytest -q tests/exact/test_compare_days.py -k test_days_bytes
```

The [checker](../scripts/compare_days.py) builds hosts, switch ports and wires
from the scenario in the adjacent JSON. It computes routes with
`ns.topos.routing.shortest_path` before reading the expected CSVs.
Find the new files in `build/compare_days/wfq/` or set
`--output DIR`. A mismatch exits with status 1 and shows the first different
row on each side, counting the header as row 1. Each packet row shows the
packet ID. Arrival and departure rows also show the time and process.

With a Days binary ([how to build it](../tests/reference/days/README.md#regeneration)),
compare a fresh TOML scenario or run 200 seeded incasts per discipline.

```sh
DAYS=/path/to/days
uv run --locked python scripts/compare_days.py scenario.toml --days "$DAYS"
for kind in FIFO SP DRR WRR WFQ
do
    uv run --locked python tests/exact/random_fifo.py --days "$DAYS" \
        --discipline "$kind" --seed 20261226 --cases 200
done
uv run --locked python tests/exact/random_tcp.py --days "$DAYS" \
    --seed 20261226 --cases 200
for mechanism in ecn pfc credit
do
    uv run --locked python tests/exact/random_fabric.py --days "$DAYS" \
        --mechanism "$mechanism" --seed 20261226 --cases 200
done
for traffic in roce mixed roce-dcqcn roce-dcqcn-mixed dcqcn dcqcn-mixed \
    selective selective-mixed selective-dcqcn selective-dcqcn-mixed hpcc hpcc-mixed \
    swift swift-mixed
do
    uv run --locked python tests/exact/random_roce.py --days "$DAYS" \
        --traffic "$traffic" --seed 20261226 --cases 200
done
```

Days writes into a temporary directory. The [incasts](../tests/exact/random_fifo.py)
use fractional transmission times and arrange for packets from different
senders to reach the same port in the same nanosecond. The lower sending
port number wins the first waiting slot, even when its packet left later.
Each scenario must have a tie where some packets enter and others drop.
Omitting `--discipline` selects FIFO. The four scheduled runs use more
flows than classes and include packets larger than DRR's base quantum.

The [fabric cases](../tests/exact/random_fabric.py) rotate through all five
disciplines. Add `--discipline DRR` to run every case with DRR, for example.
Each sender has two constant flows sharing a card and a trunk to different
destinations. Rates and delays vary per edge. PFC cases alternate host
control on and off. Some runs combine marking with PFC or credits. Each
run must drain, and a mismatch prints the seed, scenario and first differing
record.

## TCP flows

For a byte-limited `TCP` flow, the constant packet size gives the MSS.
The checker passes Days' starting windows of two segments for Reno and
one for CUBIC. ACKs drive later sends. Days ignores `arr_dist` on TCP
flows and uses a zero interval when assigning flow numbers. If two TCP
flows otherwise have the same key, Reno precedes CUBIC, and CUBIC precedes
DCTCP.

Each host queues data, retries and 40-byte ACKs together. An ACK keeps the
data flow number, takes a fresh transmission ID and follows the reverse
route. The [TCP scenarios](../tests/exact/random_tcp.py) send both
controllers' traffic toward a common host while that host sends data back.
Every case forces simultaneous arrivals to contend for a limited queue.
Longer runs exercise timeouts and repeated backoff.

The `dctcp` reference uses a switch ECN step. The receiver echoes marks
on the reverse path so the sender can adjust its window. The switch may mark
Reno and CUBIC data too, but the receiver echoes marks only for DCTCP.

## RoCE Go-back-N

For fixed-rate `RoCE`, use `congestion_control = "none"` and
specify `retransmit_timeout_ns` in `[flow.traffic.roce]`. The host link
sets the pacing rate and the constant packet size sets the MTU. Days
ignores `arr_dist` and sorts these flows with interval zero. TCP precedes
RoCE on a tie. Feedback priority, timeout, ACK cadence, NACK interval,
duplicate ACK policy, ACK size and window break ties between pairs.
For [DCQCN](model_notes.md#dcqcn), set `max_rate_gbps` in `[flow.traffic.dcqcn]`.
RoCE sorts by the full MTU time at that rate, plain `DCQCN` by its pacing interval.

Each pair reserves one ID for its pacing timer. The token has no packet
row. A frame gets a fresh ID and its full route when the card chooses the
sender, even if serialization ends after the cutoff. To record that instant
in a Python simulation, set `sender.on_frame = rec.source(route=path).put`.
Use `sink.out = rec.source(destination.tx, route=reverse)` for replies.
An ACK or NACK can echo congestion while its own `ecn_marked` stays zero.

The [reference](../tests/reference/days/roce_go_back_n.json) loses the
third of four frames. The receiver discards the fourth and NACKs byte 2000.
The sender replays both frames and receives the final ACK at 15,712 ns.
The [random incasts](../tests/exact/random_roce.py) combine five disciplines
with ECN on and off, lossy queues, PFC and credits. All traffic sets send
data in both directions. The mixed cases also put TCP and a constant source
on the same cards as RoCE. Use `--discipline WFQ`, for example, to hold the
scheduler fixed. See the [transport rules](model_notes.md#roce-go-back-n).

## RoCE selective recovery

Set `recovery = "selective"` in `[flow.traffic.roce]` and supply positive
integers for `retransmit_timeout_ns`, `reorder_packets` and `retry_limit`.
Keep `ack_every_packets = 1`, `duplicate_ack = true` and `ack_size_bytes`
at least 32. On a tie after the Go-back-N settings above, Go-back-N
sorts first, then selective flows by reorder window and retry limit.
The `selective-mixed` and `selective-dcqcn-mixed` runs add Go-back-N,
TCP and constant traffic in both directions.

The [selective reference](../tests/reference/days/roce_selective.json)
loses the same third frame. The ACK at 8,856 ns reports the fourth frame
without advancing the first missing byte. The timer from the previous ACK
at 6,856 ns expires at 36,856 ns. The sender repeats only the frame
at byte 2000. The final ACK arrives at 41,712 ns. See the
[loss and repair example](model_notes.md#roce-selective-recovery).

## RoCE with HPCC

Set `congestion_control = "hpcc"` in `[flow.traffic.roce]` and give
`base_rtt_ns` in `[flow.traffic.hpcc]`. Optional settings are `target_ppm`,
`ai_bytes`, `max_stage`, `min_rate_bps`, `max_rate_bps` and `int_bytes_per_hop`.
Use Go-back-N without a separate window. Days excludes selective recovery
from a scenario containing HPCC. The checker turns on switch telemetry
for these runs. Like fixed-rate RoCE, HPCC sorts with interval zero.
Fixed-rate flows come first on a tie. Omitted rate bounds sort as zero
before the host link supplies the default maximum rate.

The [reference](../tests/reference/days/hpcc.json) sends 8,000 payload
bytes across two switches. Eight INT bytes per switch make each frame
1,016 bytes and each ACK 80 bytes. The final ACK arrives at 19,208 ns.
The [transport test](../tests/packet/test_roce_hpcc.py) checks the stamps,
window and rate at every ACK. The `hpcc-mixed` runs add fixed-rate RoCE,
both forms of DCQCN, TCP and constant sources in both directions.
See the [incast example](model_notes.md#hpcc).

## RoCE with Swift

Set `congestion_control = "swift"` and `retransmit_timeout_ns` in
`[flow.traffic.roce]`. Use Go-back-N and omit `window_bytes`. Supply a
`[flow.traffic.swift]` table, which can be empty for the defaults.
Set `base_target_ns`, `hop_ns` and `flow_scale_ns` in whole nanoseconds.
The target counts forward links. Windows use `min_cwnd_packets`,
`max_cwnd_packets` and `initial_cwnd_packets`. The defaults are 0.001,
1,000 and 1 packet. Set `rx_packets`, `rx_bytes` and `rx_service_gbps` to
limit the receiver. Days accepts an `rx_bytes` below one full frame, which no
frame could ever enter. ns.py refuses it. The gains are `ai`, `beta`, `max_cut` and `ema_alpha`.
`rx_target` defaults to level 16 of 31.

Swift sorts with interval zero, after fixed-rate RoCE on a tie. The
targets and windows come first, then receiver settings, gains, receive
target and feedback priority. Fractional windows and gains round to
Q16.16, ties to even. Each flow reserves a pacing ID at the sender and
a drain ID at the receiver. Neither appears as a packet.

The [reference](../tests/reference/days/swift.json) sends five 1,000-byte
frames. The last ACK arrives at 40,848 ns. The [transport test](../tests/packet/test_roce_swift.py)
checks both windows, the gap and both smoothed delays after each reply.
`swift-mixed` adds TCP, constant traffic, fixed-rate RoCE and both forms
of DCQCN in both directions. The Days scalar engine rejects scenarios
combining HPCC and Swift. The two can share a card in Python.
See the [delay example](model_notes.md#swift).

## Rail ECMP

The [network tests](../tests/topos/test_days_network.py) run the two ECMP
references through `Network` and compare the same three CSVs. In
[`ecmp_rail`](../tests/reference/days/ecmp_rail.json) the first TCP message
crosses spine 9 and the second crosses spine 8. ACKs for both cross spine 8.
Days numbers the switches from zero. The [Python example](model_notes.md#rail-ecmp)
adds six to each switch ID to leave room for four GPUs and two reserved
NVSwitch IDs.

```sh
uv run --locked pytest -q tests/topos/test_days_network.py -k ecmp
```

With a Days binary, the [rail check](../tests/exact/random_rail.py) generates
SpectrumX fabrics and uses `SimAiEcmp`. It sorts the explicit flows before
assigning one source port per message, starting at 10000 independently for
each ordered GPU pair. NIC and uplink rates differ. Days uses a single
`link_delay_ns` for both tiers, varied between runs. The mixes cover TCP,
RoCE, ECN, short queues, PFC and credits. A mismatch prints the seed,
scenario and first differing row. The count excludes inputs Days refused.

```sh
uv run --locked python tests/exact/random_rail.py --days "$DAYS" --seed 20261227 --cases 200
```

## Collectives, NVLink and fat-tree ECMP

The [collective check](../tests/exact/random_collective.py) cycles through
eleven collective algorithms and a case with plain flows on a fat tree.
Some fat trees also carry flows and collectives together. The check uses
shortest paths on a switch tree, `FatTreeEcmp` on fat trees and
`SimAiEcmp` on rail fabrics. Transfers within a server use NVLink, with
both the port and load models for all-to-all traffic.

For each seed the check compares all three packet CSVs byte for byte.
It also checks the endpoints, byte range, channel and start, send and
receive times of every message in `collective.csv`. A compute step after
each exchange reveals when each rank finishes, even for a local ring
that Days folds into one timer per rank. Two exchanges can start together
or the second can wait for that compute step at each rank.

```sh
uv run --locked python tests/exact/random_collective.py --days "$DAYS" --seed 20261227 --cases 400
uv run --locked python tests/exact/random_collective.py --days "$DAYS" --algorithm nvls \
  --seed 10 --cases 1
```

Use `--help` for the algorithm names. To replay a mismatch, use its
algorithm and seed with `--cases 1`. The final counts separate refusals
from matches. A tie means two or more packets reached the same switch
output in the same nanosecond.

## Per-packet spraying

The [network tests](../tests/topos/test_days_network.py) check all three
CSVs for [`spray_random`](../tests/reference/days/spray_random.json) and
[`spray_permute`](../tests/reference/days/spray_permute.json). Each sends
eight packets from host 0 to host 6 on a four-port fat tree. These are
nodes 20 and 32 in the [Python example](model_notes.md#per-packet-spraying).
To replay these references, use `seed=7` and `flow_key=7044965913799401231`.

Days makes its choice when a host queues a data packet or builds a RoCE
frame. Pauses, credits and other flows can delay a packet without changing
the order of a flow's sends. So `random`, `permute` and `ecmp` count at
the first switch. The test also counts at the host and checks the path
index on arrival, even on a drop. Replies use the first path from receiver
to sender.

In `ecmp` mode the permutation visits `entropy_count` values (1 to 65536).
For each value, ns.py computes the path once. At each fork Days hashes
the seed, flow key, value, switch number and hop number. Both numbers
start at zero. Use the order of `net.switches` for the switch numbers.
For example, node 6 in the four-port tree is switch 0.

`feedback` must choose at the host because a mark can return while a
packet waits to leave. DCTCP ACKs and selective RoCE replies that echo
congestion, and every DCQCN CNP, start or renew the echoed value's hold
before the sender reacts. Reno and CUBIC never echo marks. A hold expires
at its deadline. Each skip consumes one position, even if the search wraps
within the current permutation. The next send starts at the resulting
position in the appropriate round.

```sh
uv run --locked pytest -q tests/topos/test_days_network.py -k spray
uv run --locked python tests/exact/random_spray.py --days "$DAYS" \
    --mode ecmp --seed 891030000 --cases 500
uv run --locked python tests/exact/random_spray.py --days "$DAYS" \
    --mode feedback --seed 891033000 --cases 500
```

The [seeded check](../tests/exact/random_spray.py) reads the flow keys in
sorted flow order from Days' `state.txt`. It runs the network from the scenario
and those keys before comparing any CSVs. Omit `--mode` to cycle through the
modes. `ecmp` runs draw 1 to 64 values, sometimes fewer than the number of
paths. `feedback` runs draw 1 to 8 and longer flows, so that a flow returns to
a value while it is held. They enable ECN, draw holds of 1 to 200 µs and
saturation thresholds of 1 to 100 percent, and count holds and skips. The check
runs on fat trees and rail fabrics with all five queue disciplines. Traffic
includes constant sources, Reno, CUBIC, DCTCP with ECN, selective RoCE with and
without DCQCN, and plain DCQCN. Short queues cause drops and retries. Other
runs enable PFC or link credits. To replay a mismatch, use the reported seed,
mode and `--cases 1`. Inputs refused by Days are counted separately.

## Switch settings

Each directed switch link has its own queue. The scenario's `[switch]`
table supplies the discipline and `capacity`, the number of waiting packets
across all classes. Zero means unlimited. Arrivals at a single instant see
the queue before the next service choice. Number the flows in sorted order
starting at zero. For a table of length `n`, flow `f` uses class `f % n`.

| Reference | Discipline | Class table |
| --- | --- | --- |
| `fifo` | FIFO | One queue |
| `sp` | Static priority | `priorities`, larger first. Missing or empty defaults to `[1]`. |
| `drr` | Deficit round robin | `weights` set relative byte grants. |
| `wrr` | Weighted round robin | `weights` count packets per visit. |
| `wfq` | Weighted fair queueing | `weights` divide fluid service among backlogged classes. |

See [scheduling choices](model_notes.md#scheduling-choices) for credit,
virtual finish tags and tie breaking. The [port replay](../tests/scheduler/test_days_scalar.py)
can isolate a scheduling decision using the recorded arrivals at one port.
The full-network check generates those arrivals from the source traffic.

## Marking and flow control

The checker uses the same [queue options](model_notes.md#marking-and-link-control)
as a simulation written directly in Python.

| Reference | Settings and behavior |
| --- | --- |
| `ecn_step` | Equal ECN thresholds mark data at the threshold and above. |
| `ecn_ramp` | A seeded draw uses the port and transmission ID. The CSV records the resulting CE bit. |
| `pfc` | `link.mode = "Pfc"` monitors each input and priority. `host_links = true` extends pauses to hosts. |
| `link_credits` | `link.mode = "Credit"` reserves whole units on each link into a switch. Starting service frees units for return. |

Use `switch.ecn` for one ramp or `switch.ecn_by_rate` for a ramp per
egress rate. Both use `switch.ecn_capacity_bytes` in place of the packet
limit. A flow's PFC priority is independent of its scheduling class. A zero
XOFF or zero pause quanta disables the priority. Reverse control messages
use the corresponding link's rate and propagation delay. They each cost
one event and have no packet rows. Their effects appear in the data
departures, arrivals and delivery order.

## Record a link without Days

Connect sources on one machine to the same `host.tx`. The queue assigns
`packet.uid` to each transmission, including every retry and ACK.
This keeps TCP byte offsets and the local counters of several
`DistPacketGenerator` flows in `packet.packet_id`. For a full route,
connect the source to `rec.source(host.tx, route=[...])`. Without a host
the recorder uses `packet_id` when `uid` is absent, so the source must
supply unique numbers. For several hosts use distinct `Origin` numbers
and a common `process_count` to avoid collisions.

Place the departure tap between the sender and its wire, and the arrival
tap after the wire. The departure tap sees the last bit leave the sender
before propagation begins. Replacing `wire.put` can miss packets whose
arrival the sender booked in advance.

```python
import simpy
from ns.host.host import Host
from ns.packet.constant import ConstantSource
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.port.wire import Wire
from ns.utils.recorder import Recorder

env = simpy.Environment()
host = Host(env, rate=8e9)
for flow_id in (0, 1):
    ConstantSource(host, 100, 1e-6, size=200, flow_id=flow_id)
host.out = port = Port(env, rate=8e9)
wire = Wire(env, 1e-7, origin=port.origin)
sink = PacketSink(env)
rec = Recorder(env)
port.out = rec.departure(wire, link=0, source=0, target=1)
wire.out = rec.arrival(sink, link=0, node=1, disposition="delivered")
env.run()
rec.write("build/trace")
```

## Coverage

All 34 [references](../tests/reference/days/README.md) are part of
`pytest`, which compares their packet records byte for byte:

- `scripts/compare_days.py` runs eighteen of them: constant
  `PacketDistribution` flows, Reno, CUBIC, DCTCP, DCQCN, HPCC, Swift,
  fixed-rate RoCE with Go-back-N or selective recovery, the five queue
  disciplines with TailDrop, marking and link control.
- The [ECMP](#rail-ecmp) and [spraying](#per-packet-spraying) tests run
  `ecmp_fat_tree`, `ecmp_rail`, `spray_random` and `spray_permute`.
- The [collective tests](../tests/collectives/) run the other twelve. They
  also compare the time at which each rank finishes.

Fresh runs support explicit flows on custom graphs, including per-edge
delays and rates. With the shortest-path policy, `shortest_path` breaks
ties by switch ID as Days does for both flows and collectives. The
[collective check](#collectives-nvlink-and-fat-tree-ecmp) also exercises
ECMP. Each link rounds serialization up to whole nanoseconds. A
queued packet has a descriptor, and a packet in flight can have a departure
without a matching arrival.

## Where a run stops

A Days run includes the last nanosecond of its `duration`, while SimPy stops
just before `until`. For a duration of `d` nanoseconds, run until
`seconds(d + 1)`, with `seconds` from `ns.utils.schedule`.

Give the same time to sources that can still have packets to send then:
`finish` for a `ConstantSource`, and `finish_time` of the `Flow` for a
`DCQCNSource`. These sources reserve the ID of their next packet in advance.
As in Days, they then reserve none for a packet after the stop, except for the
first packet of each flow. Without the stop time, later packets of the same host
would have different IDs than in Days.
