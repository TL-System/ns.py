# Comparing packet traces with Days

For one scenario, **exact** means all bytes of `departures.csv`, `arrivals.csv`
and `packets.csv` match a Days `--engine scalar --observe full` run. This
includes every packet ID, link, time, disposition and route, the order of
tied events, headers and line endings. The check excludes internal state and
protocol transition files.

## Run the check

From the repository root, the [recorded reference](../tests/reference/days/)
needs only Python and the project dependencies.

```sh
uv run --locked python scripts/compare_days.py tests/reference/days/fifo
```

The checker builds hosts, ports and wires from the scenario in the adjacent
JSON. It computes routes with `ns.topos.routing.shortest_path` before reading
the expected CSVs. Find the new files in `build/compare_days/fifo/` or set
`--output DIR`. A mismatch exits with status 1 and shows the first different
row on each side, counting the header as row 1. For a packet descriptor the
reported time is the injection time inferred from its position in the flow.

With a Days binary, compare a fresh TOML scenario or run 200 seeded incasts.

```sh
uv run --locked python scripts/compare_days.py scenario.toml --days /path/to/days
uv run --locked python tests/exact/random_fifo.py --days /path/to/days
```

Days writes into a temporary directory. The incasts use fractional transmission
times and arrange for packets from different senders to reach the same port in
the same nanosecond. The lower sending port number wins the first waiting slot,
even when its packet left later.

## Record a link without Days

Several `ConstantSource` flows need a shared `Host` to number their packets
uniquely, and `DistPacketGenerator` and TCP will get this numbering in the
next step. Each transmission, including a retry, needs its own ID.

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

The `fifo` reference covers constant `PacketDistribution` flows and FIFO
TailDrop. Fresh runs support explicit flows on custom graphs with a unique
shortest path, including per-edge delays and rates. **Graphs with several
equal shortest paths are uncovered even without ECMP.** The checker warns
when a flow has a choice, then compares the actual routes. Each link rounds
serialization up to whole nanoseconds. The run includes the final nanosecond
of the scenario. A queued packet has a descriptor, and a packet in flight
can have a departure without a matching arrival.

The remaining references are outside this end-to-end check.

- Scheduling and link control include `sp`, `drr`, `wrr`, `wfq`, `ecn_step`,
  `ecn_ramp`, `pfc` and `link_credits`.
- Transport and routing include `reno`, `cubic`, `dctcp`, `dcqcn`, `roce_go_back_n`,
  `roce_selective`, `hpcc`, `swift`, `ecmp_fat_tree`, `ecmp_rail`, `spray_random`
  and `spray_permute`.
- Collective and local transfers include `ring_allreduce`, `allgather`,
  `reduce_scatter`, `all_to_all`, `seeded_all_to_all`, `send_recv`, `double_tree`,
  `halving_doubling`, `hierarchical`, `nvls`, `broadcast` and `nvlink`.
