# Comparing packet traces with Days

For one scenario, **exact** means all bytes of `departures.csv`, `arrivals.csv`
and `packets.csv` match a Days `--engine scalar --observe full` run. This
includes every packet ID, link, time, disposition and route, the order of
tied events, headers and line endings. The check excludes internal state and
protocol transition files.

## Run the check

From the repository root, run one of the [recorded references](../tests/reference/days/)
or check all five queues plus Reno and CUBIC with pytest. These commands work without
a Days installation.

```sh
uv run --locked python scripts/compare_days.py tests/reference/days/wfq
uv run --locked python scripts/compare_days.py tests/reference/days/reno
uv run --locked python scripts/compare_days.py tests/reference/days/cubic
uv run --locked pytest -q tests/exact/test_compare_days.py -k test_days_bytes
```

The [checker](../scripts/compare_days.py) builds hosts, switch ports and wires
from the scenario in the adjacent JSON. It computes routes with
`ns.topos.routing.shortest_path` before reading the expected CSVs.
Find the new files in `build/compare_days/wfq/` or set
`--output DIR`. A mismatch exits with status 1 and shows the first different
row on each side, counting the header as row 1. Each packet row shows the
packet ID. Arrival and departure rows also show the time and process.

With a Days binary, compare a fresh TOML scenario or run 200 seeded incasts
per discipline.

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
```

Days writes into a temporary directory. The [incasts](../tests/exact/random_fifo.py)
use fractional transmission times and arrange for packets from different
senders to reach the same port in the same nanosecond. The lower sending
port number wins the first waiting slot, even when its packet left later.
Each scenario must have a tie where some packets enter and others drop.
Omitting `--discipline` selects FIFO. The four scheduled runs use more
flows than classes and include packets larger than DRR's base quantum.

## TCP flows

For a byte-limited `TCP` flow, the constant packet size gives the MSS.
The checker passes Days' starting windows of two segments for Reno and
one for CUBIC. ACKs drive later sends. Days ignores `arr_dist` on TCP
flows and uses a zero interval when assigning flow numbers. If two TCP
flows otherwise have the same key, Reno precedes CUBIC.

Each host queues data, retries and 40-byte ACKs together. An ACK keeps the
data flow number, takes a fresh transmission ID and follows the reverse
route. The [TCP scenarios](../tests/exact/random_tcp.py) send both
controllers' traffic toward a common host while that host sends data back.
Every case forces simultaneous arrivals to contend for a limited queue.
Longer runs exercise timeouts and repeated backoff.

The checker also accepts unmarked DCTCP. The recorded DCTCP case needs ECN
marking in the switch. A [test-only threshold queue](../tests/exact/test_compare_days.py)
checks that case separately.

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

## Record a link without Days

Connect sources on one machine to the same `host.tx`. The queue assigns
`packet.uid` to each transmission, including every retry and ACK.
This keeps TCP byte offsets and the local counters of several
`DistPacketGenerator` flows in `packet.packet_id`. For a full route,
connect the source to `rec.source(host.tx, route=[...])`. Without a host
the recorder uses `packet_id` when `uid` is absent, so the source must
supply unique numbers. For several hosts use distinct `Origin` numbers
and a common `process_count` to avoid collisions.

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
wire = Wire(env, lambda: 1e-7, origin=port.origin)
sink = PacketSink(env)
rec = Recorder(env)
port.out = rec.departure(wire, link=0, source=0, target=1)
wire.out = rec.arrival(sink, link=0, node=1, disposition="delivered")
env.run()
rec.write("build/trace")
```

## Coverage

The seven references cover constant `PacketDistribution` flows, Reno and
CUBIC with TailDrop. Fresh runs support explicit flows on custom graphs with a unique
shortest path, including per-edge delays and rates. **Graphs with several
equal shortest paths are uncovered even without ECMP.** The checker warns
when a flow has a choice, then compares the actual routes. Each link rounds
serialization up to whole nanoseconds. The run includes the final nanosecond
of the scenario. A queued packet has a descriptor, and a packet in flight
can have a departure without a matching arrival.

The remaining references are outside this end-to-end check.

- Marking and link control include `ecn_step`, `ecn_ramp`, `pfc` and `link_credits`.
- Transport and routing include `dctcp`, `dcqcn`, `roce_go_back_n`,
  `roce_selective`, `hpcc`, `swift`, `ecmp_fat_tree`, `ecmp_rail`, `spray_random`
  and `spray_permute`.
- Collective and local transfers include `ring_allreduce`, `allgather`,
  `reduce_scatter`, `all_to_all`, `seeded_all_to_all`, `send_recv`, `double_tree`,
  `halving_doubling`, `hierarchical`, `nvls`, `broadcast` and `nvlink`.
