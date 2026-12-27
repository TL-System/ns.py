# Model notes for network experiments

ns.py teaches network behavior through small SimPy components. A source calls
`out.put(packet)`. A port or scheduler serializes packets, a wire adds propagation
delay, and a sink records arrivals.

The [test suite](../tests/) groups checks by component. The TCP CPU fixtures and
the [packet records](../tests/reference/days/README.md) use Days `fa99eb32`. The
older FIFO and scheduler CPU fixtures use `9ff20eac`. Ordinary pytest runs read
the recorded fixtures without Rust or Days. [Reference
instructions](../tests/reference/README.md) describe regeneration.

## Contents

- [Time, size, and observation](#time-size-and-observation)
- [Links](#links) and [booking ahead](#booking-ahead)
- [Network](#network)
- [Topologies and routes](#topologies-and-routes)
- [Rail ECMP](#rail-ecmp)
- [Per-packet spraying](#per-packet-spraying)
- [Scheduling choices](#scheduling-choices)
- [Marking and link control](#marking-and-link-control):
  [ECN](#ecn), [PFC](#priority-flow-control), [credits](#link-credits)
- [Congestion control and transport](#congestion-control-and-transport):
  [Go-back-N](#roce-go-back-n), [HPCC](#hpcc), [Swift](#swift),
  [selective recovery](#roce-selective-recovery), [DCQCN](#dcqcn)
- [Collective transfers](#collective-transfers)
- [NVLink on a rail fabric](#nvlink-on-a-rail-fabric)
- [RED, shaping, sources, and real traffic](#red-shaping-sources-and-real-traffic)

## Time, size, and observation

| Quantity | Unit or meaning |
| --- | --- |
| Simulation clocks, arrival distributions, RTT/RTO | Seconds at the API. TCP senders schedule on whole nanoseconds. |
| `Packet.size`, buffer byte limits, token capacities | Bytes; generic packets may have fractional size for analytical queue models. Payload is opaque and does not determine serialization size. |
| Port/scheduler/shaper link rates | Bits/second. Service takes `8 * packet.size / rate` seconds. FIFO ports and schedulers round each transmission up to a whole nanosecond. Port rate zero means unlimited service. Schedulers raise a `ValueError` for a rate that is not positive. |
| `StackDelayer.speed` | Bytes/second. |
| TCP sequence, window, flight, and application volume | Whole bytes at the transport boundary. CUBIC retains fractional window credit. |
| `PacketSink.waits` | `env.now - packet.time`: end-to-end delay including service and propagation, not just queue waiting. TCP retries retain the first-transmit time. |

A `Port` or `REDPort` can have two limits on its queue. A scheduler has only the
second one, `waiting_limit`. In a switch, `buffer_size` also limits the resident
packets of an output with a scheduler.

- `qlimit` counts resident packets, or bytes with `limit_bytes=True`. It includes
  local service and packets retained for a zero-buffer downstream component.
  An exact fit is accepted, `None` is unlimited, and zero admits nothing.
  A departure or downstream release at the arrival's nanosecond still counts
  for admission, even if the callback already ran.
- `waiting_limit` counts packets whose service starts at or after the arrival's
  nanosecond. With a limit of one, an idle port accepts only the first of two
  simultaneous arrivals. One nanosecond later that packet can still be in
  service while a second packet joins the queue. As in Days, zero means
  unlimited here. Both limits apply when set together.

`PortMonitor` samples occupancy after deliveries at the same instant. It counts
retained packets until release and subtracts local service by default. Sampling
intervals in seconds must round to at least one nanosecond. A drained port
reports zero packets and bytes.

Scheduler `size()` and `byte_size()` describe only work waiting for local service.
`ServerMonitor` samples after deliveries and service choices at each instant.
A packet that replaces a finishing packet immediately counts only when the
sample includes service. The monitor uses the class assigned at admission
and excludes downstream retention. As with `PortMonitor`, the sampling
interval must round to at least one nanosecond.

On both packet switches, `buffer_size` limits resident packets per output,
including the packet in service. An exact fit is accepted, zero admits
nothing and `None` is unlimited. A departure in the arrival's nanosecond
still counts for admission. Both switches return `None` on a drop.

For packet admission, `put(packet)` returns `None` on a drop and any other
value on acceptance. A demux passes through the selected output's result
and drops packets with no route. A `TrTCM` passes through its output's result.
A splitter passes through that of its first output, which gets the original
packet. Ports, wires, schedulers and packet sinks return an already processed
event on acceptance, so a yielding sender can continue immediately. The `put` of
a `Host`, and that of a TCP or RoCE sender, which takes ACKs, always return `None`,
because they deliver a packet and do not admit it. To send from a host, use
`host.tx.put`, which returns an event.

## Links

A host, port or scheduler adds the serialization delay, `8 * size / rate`
seconds, and a [`Wire`](../ns/port/wire.py) adds the propagation delay.

Connect `port.out = wire = Wire(env, 5e-6, origin=port.origin)` for 5 µs of
propagation and set `wire.out` to the next element.

A FIFO `Port` reads its rate and `out` when it admits a packet. Changing
either affects only later admissions. Service starts when both packet and
link are ready. Rate zero skips serialization and forwards inside `put()`.
A `Host` or scheduler reads `out` when it chooses a packet to send.

The delay of a `Wire` is a number of seconds or a function that returns one
delay. The wire tests loss when a packet enters. If the delay is a function, it
is then called once for each survivor. Entry time and delay are rounded to the
nearest nanosecond. Delays overlap, but packets cannot overtake one another.
`wire.packets_rec` counts entries including losses, and `wire.store.items`
lists the packets in flight.
In v0.5.0 the wire drew loss and delay later, when its process reached the
packet. With a shared random generator, a seeded run with random loss or delay
can now differ.

Pass `origin=port.origin` to the wire following a port. Simultaneous FIFO
deliveries run in origin order, then in sequence within each origin. The
[FIFO replay](../tests/port/test_fifo_replay.py) uses a separate set of
[recorded Days scalar runs](../tests/reference/days/). It compares admission
decisions and complete departure rows for FIFO ports without marking, pauses
or credits. Times must agree to the nanosecond.

At one instant, packet deliveries run in the arrival phase, followed by
timers and then scheduler choices. A port's `origin` orders its events within
a phase. Ordinary SimPy timeouts precede origin-ordered arrivals at the same
time. An ACK that arrives at the retransmission deadline cancels the timeout
regardless of which event was scheduled first.
See the [TCP timing contract](tcp_timing.md) for the tested boundary behavior.

### Booking ahead

Normally a packet takes one event when its last bit leaves the sender, and a
second one when it arrives at the far end of the wire. A host or scheduler has
one more, for choosing the packet. If the delay of the wire is a number, the
sender knows the arrival time in advance and books it at once. A host or
scheduler then takes two events instead of three, a `Port` one instead of two.
The packet arrives at the same time either way.

Only a `Port`, a `Host` or a scheduler books ahead, and only when its `out` is a
`Wire` that was given the sender's origin (`origin=port.origin`) and a delay of
at least 1 ns. `Wire(env, 5e-6)` alone gets a new origin and never books. A
packet takes the ordinary events instead if:

- the delay is a function, so `lambda: 5e-6` costs one event more than `5e-6`;
- the wire has a `loss_dist` or `debug=True`;
- another element, such as a tap or a stage, is between sender and wire;
- stages [share its buffer place](#scheduling-choices), because the place must
  be released when the last bit has left;
- a scheduler's link uses [credits](#link-credits), because the next choice
  must see the credits of that moment;
- a `Port` still has ordinary departures ahead of this one.

PFC and telemetry do not prevent it. A `Port` with rate zero hands the packet
over inside `put()`, so it has no event to save.

A booked packet has left its sender at the exact end of serialization, even if
the simulation stops at that instant: `current_packet`, `current_class` and
`packet_in_service()` of a scheduler already exclude it. An ordinary departure
stays resident until its event runs. Both still count for admission in that
nanosecond. The sender sets `packet.current_time` to the entry time at once, but
`wire.store` and `wire.packets_rec` include the packet only once it has
entered. Read `wire.store` and `port.store` again for each new snapshot.

These rules apply to changes during a run:

- To watch departures, insert a [tap](exact.md#record-a-link-without-days)
  before the wire. Replacing `wire.put` can miss packets that were booked.
- While a booked packet has yet to enter the wire, setting `delay_dist`,
  `loss_dist` or `debug` raises `ValueError`. For loss that varies, install a
  function before the run and let its answer change.
- A wire that books ahead has one sender. A second one gets a `ValueError` if
  its packet enters before or together with the last booked one. To share a
  wire, set `wire.delay_dist = lambda: delay` before the run. A wire that does
  not have its sender's `origin` never books ahead.

## Network

[`Network(env, graph, rate, delay=0)`](../ns/topos/network.py) connects both
directions of each edge in a simple undirected graph. Give nodes a `type` of
`host` or `switch` and each host one link. `buffer_size` may follow `delay`, and
the options after it are keywords. The options for queues and schedulers apply
to every switch output. `credit` also applies to the hosts, and so does `pfc` if
you give it `host_links=True`.

| Option | Meaning | More |
| --- | --- | --- |
| `rate` | Bits/s of every link, unless its edge has `rate`. Required. | [Topologies](#topologies-and-routes) |
| `delay` | Propagation seconds, unless its edge has `delay`. Default 0. | [Links](#links) |
| `buffer_size` | Resident packets per switch output. Default unlimited. | [Limits](#time-size-and-observation) |
| `server` | `"FIFO"` (default), `"SP"`, `"DRR"`, `"WRR"`, `"WFQ"` or `"VirtualClock"`. | [Scheduling](#scheduling-choices) |
| `weights` | One value per class: weights, priorities for `"SP"`, seconds per bit for `"VirtualClock"`. Needed unless `server` is `"FIFO"`. | [Scheduling](#scheduling-choices) |
| `flow_classes` | Maps a packet to its class. Default: its flow ID. | [Scheduling](#scheduling-choices) |
| `waiting_limit` | Waiting packets per switch output. 0 (default) is unlimited. | [Limits](#time-size-and-observation) |
| `ecn` | An `ECNRamp` that marks data. Its byte limit replaces `waiting_limit`. | [ECN](#ecn) |
| `pfc` | A `PFC` that pauses the switch before a long queue, and hosts too with `host_links=True`. | [PFC](#priority-flow-control) |
| `credit` | A `Credit` for every link into a switch. Not with `pfc`. | [Credits](#link-credits) |
| `telemetry` | Switches stamp HPCC data. Default `False`. | [HPCC](#hpcc) |

Pass a [host path](../ns/topos/routing.py) to `net.route(fid, path)` to route
data and replies. Send via `net.hosts[src].tx` and set
`net.hosts[dst].receivers[fid]` to the sink. Give TCP and RoCE endpoints
`host=net.hosts[node]`. A packet without a route raises an error.

Each direction of a link is an output followed by a `Wire`, also at zero delay.
The output `net.ports[u, v]` is a host, port or scheduler, and its `out` starts
as `net.wires[u, v]`. You can put a stage between them:

```python
stage.out = net.ports[u, v].out
net.ports[u, v].out = stage
```

The [fat-tree example](../examples/fattree.py) shows how to replace a
transmitter. For a [shared buffer](#scheduling-choices), use
`net.switches[u].egress_ports[net.port_numbers[u, v]]`.

PAUSE frames and credits take the `reverse_delay` of `pfc` or `credit`, which
defaults to zero, so set it to the link delay.

Numeric `env.run(until=t)` stops before ordinary events at `t`. Finite
simulations can drain with `env.run()` if no monitor or source runs forever.
Otherwise use an explicit observation boundary and inspect outstanding work. A
user process that samples at a completion timestamp can run before the
delivery.

## Topologies and routes

Each of these modules in [`ns/topos`](../ns/topos/) has a `build` function that
returns a NetworkX graph for [`Network`](../ns/topos/network.py).

| Call | Shape |
| --- | --- |
| `fattree.build(k)` | Three layers of `k`-port switches, with `k**3 / 4` hosts. |
| `leaf_spine.build(leaves, spines, hosts_per_leaf=1)` | Every leaf links to every spine. |
| `rail.build(gpus, gpus_per_server, nics_per_asw, psws)` | A rail-optimized GPU fabric. |
| `dragonfly.build(routers_per_group, global_ports_per_router, hosts_per_router=1)` | Fully meshed groups, one link between each pair of groups. |
| `torus.build(dim, n)` | A ring, grid or cube that wraps around, one host per switch. |

Every node has a `type`, "host" or "switch", and a `layer`. The builders set no
rate or delay, so `rate` (bits/s) and `delay` (seconds) of `Network` apply to
every link. Set the `rate` or `delay` attribute of an edge to override them in
both directions. You can also pass your own graph if each node has a `type` and
each host has one link.

A path is a list of node names from one host to another.
[`ns.topos.routing`](../ns/topos/routing.py) finds them:

- `shortest_path(graph, src, dst)` returns one shortest path.
- `all_shortest_paths(graph, src, dst)` returns all of them, for nodes whose
  names can be sorted, such as all integers or all strings.
- `ecmp(paths, flow_id, seed=0)` picks one of them by a hash of the flow ID.
  This hash is not that of Days. To compare with Days use `fat_tree_ecmp` or
  `rail.ECMP`.
- `fat_tree_ecmp(paths, flow_hash)` picks one on a fat tree as Days does, with
  the hash from `fat_tree_flow_hash`.

Here two spines give two paths between hosts on different leaves, and the
uplinks are faster than the host links.

```python
import simpy

from ns.packet.constant import ConstantSource
from ns.packet.sink import PacketSink
from ns.topos import leaf_spine
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, ecmp

env = simpy.Environment()
graph = leaf_spine.build(leaves=2, spines=2, hosts_per_leaf=2)
for _, _, edge in graph.edges(data=True):
    if edge["type"] == "leaf_spine":
        edge["rate"] = 16e9
net = Network(env, graph, rate=8e9, delay=100e-9)

paths = all_shortest_paths(graph, 4, 6)
net.route(0, ecmp(paths, 0))
net.hosts[6].receivers[0] = sink = PacketSink(env)
ConstantSource(net.hosts[4], packet_size=1000, interval=1e-6, size=3000)
env.run()
print(paths, sink.packets_received[0])
# [[4, 2, 0, 3, 6], [4, 2, 1, 3, 6]] 3
```

## Rail ECMP

By default, replies retrace the data path. Pass `reply_path` to
[`net.route`](../ns/topos/network.py) to send them another way. Both paths
must join the same two hosts in opposite directions, following existing
links without visiting a node twice.

On a [rail fabric](../ns/topos/rail.py), a GPU sends through its rail switch.
When the destination is on another rail switch, each switch independently
hashes the outgoing packet header to choose a spine. This is equal-cost
multipath routing (ECMP). Keep one `rail.ECMP` per run and call `routes` once
per message in flow order. Each new message from GPU 1 to GPU 2 gets the
next source port, so it can take a different path. Retries keep the same paths.

```python
import simpy

from ns.flow.cc import TCPReno
from ns.flow.flow import Flow
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.topos import rail
from ns.topos.network import Network

env = simpy.Environment()
graph = rail.build(gpus=4, gpus_per_server=2, nics_per_asw=2, psws=2)

# Use the network default for the 8 Gbit/s NIC links and override the uplinks.
for _, _, edge in graph.edges(data=True):
    if edge["type"] == "rail_spine":
        edge["rate"] = 16e9
net = Network(env, graph, rate=8e9, delay=100e-9)
router = rail.ECMP(graph)

for fid, start in enumerate([0, 10e-6]):
    path, reply = router.routes(1, 2)
    net.route(fid, path, reply_path=reply)
    stream = Flow(fid, 1, 2, size=2000, start_time=start)
    net.hosts[2].receivers[fid] = TCPSink(env, host=net.hosts[2])
    cc = TCPReno(mss=1000, cwnd=2000)
    TCPPacketGenerator(env, stream, cc, host=net.hosts[1])

env.run()
print(net.switches[9].demux.packets_received, net.switches[8].demux.packets_received)
```

This prints `2 6`. Spine 9 carries the first two data packets. Spine 8 carries
the next two and all four ACKs. ACKs and NACKs, with any ECN echo they carry,
and congestion notifications (CNPs) follow the reply path with the data flow's
ID.

[Priority flow control](#priority-flow-control) and [credit returns](#link-credits)
travel one link back to the transmitter that sent the packet, on either path.
Set `reverse_delay` to the link's propagation delay. [HPCC](#hpcc) reserves
space for one stamp per data switch. ACKs and NACKs carry those stamps
unchanged, even when they visit more or fewer switches on the way back.

## Per-packet spraying

Ordinary ECMP chooses a path once per flow. [`net.spray`](../ns/topos/network.py)
chooses again for every data packet. Try each policy on the same eight packets
in a fat tree. Each of the four paths passes through a different core switch,
numbered 0 to 3. To see the effect of congestion, set the queue leading to
core 1 to mark every 1,000-byte packet. The [DCQCN](#dcqcn) receiver sends
a notification (CNP) for each mark.

```python
import simpy

from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.scheduler.ecn import ECNRamp
from ns.topos import fattree
from ns.topos.network import Network
from ns.topos.routing import all_shortest_paths, ecmp

graph = fattree.build(4)
paths = all_shortest_paths(graph, 20, 32)

for policy in ("per-flow", "random", "permute", "ecmp", "feedback"):
    env = simpy.Environment()
    net = Network(env, graph, rate=8e9, ecn=ECNRamp(64000, 64000, 1, 64000))
    net.ports[4, 1].ecn = ECNRamp(1000, 1000, 1, 64000)

    if policy == "per-flow":
        net.route(0, ecmp(paths, 0, seed=7))
    elif policy == "feedback":
        net.spray(0, paths, mode=policy, seed=7, entropy_count=4, hold=100e-6, saturated_pct=100)
    elif policy == "ecmp":
        net.spray(0, paths, mode=policy, seed=7, entropy_count=4)
    else:
        net.spray(0, paths, mode=policy, seed=7)

    flow = Flow(0, 20, 32, size=8000)
    sink = DCQCNSink(env, host=net.hosts[32])
    DCQCNSource(env, flow, DCQCN(2e9), host=net.hosts[20], mtu=1000, sink=sink)
    env.run()

    # Count only the upward links from aggregation to core, so CNPs stay out.
    print(policy, [net.wires[p[2], p[3]].packets_rec for p in paths])
```

```text
per-flow [0, 0, 8, 0]
random [4, 2, 1, 1]
permute [2, 2, 2, 2]
ecmp [0, 6, 0, 2]
feedback [0, 3, 0, 5]
```

`random` draws independently for every send. `permute` (the default) visits
each path once per round. Every round draws a new starting position and
walks forward or backward from there.

`ecmp` walks through **entropy values** the same way. The sender needs no
knowledge of the paths: it changes a number in the packet, and each switch
with a choice hashes that number, together with the flow key, the seed and
its own position, to pick an output. With `entropy_count=4`, a round uses
values 0 to 3 once each. Here three values lead to core 1 and one to core 3.
Even a full round can miss a path. More values spread the packets more evenly.

`feedback` skips a value for `hold` seconds after a marked reply reaches
the sender. Here each CNP holds one of the three values leading to core 1
for 100 µs. Once all three are held, only the value leading to core 3
remains. If at least `saturated_pct` percent of the values are held, the
sender ignores the holds until the share drops below that threshold. Only
DCTCP, selective RoCE and DCQCN sources hear of marks. Any other flow sprays as
with `ecmp`.

With the same seed (default 0) and integer flow ID, the order repeats across
runs. Supply an integer `flow_key` for a named flow or to
[repeat Days' choices](exact.md#per-packet-spraying).

With `feedback`, the sending host chooses `packet.spray_value` and writes
the path number into `packet.spray_index` when it queues the packet or
builds the RoCE frame. In the other modes the first switch writes the path
number before admission. A retransmission gets a fresh choice. The
flow ID and scheduling class stay the same on every path. ACKs, NACKs,
ECN echoes and CNPs retrace the first path in the list unless you give
`reply_path` separately. PAUSE frames and credits still go back one link.

Different queueing delays can reorder packets. TCP responds with duplicate
ACKs and may retransmit a segment that is still on the way. For reliable
RoCE, use selective recovery. Go-back-N treats reordering as loss. Days
refuses spraying with Go-back-N, HPCC or Swift. ns.py does not check this.

## Scheduling choices

All six schedulers [share a service loop](../ns/scheduler/base.py). A scheduler
chooses after arrivals and timers at that instant, then sends the packet.
The transmission time is rounded up to whole nanoseconds. At its end the packet
enters the next component. Service is nonpreemptive: once it begins, the packet
keeps its turn. An idle scheduler has no pending event. It reads `out` at the
choice, so rewiring affects packets still waiting. An optional `origin` orders
simultaneous events within a phase.

With a fixed wire of its own, a scheduler [books ahead](#booking-ahead). The
next choice can then run as soon as the transmission ends.

By default each flow has its own class. A `flow_classes` function assigns
the class at admission without changing the packet's routing ID. For Days'
class mapping, use `lambda packet: packet.flow_id % len(weights)` with numeric
flows. The optional `waiting_limit` counts packets across classes before
service starts, including a burst reaching an idle link. Zero and `None`
mean unlimited. A drop returns `None`. An admission returns an event that
a SimPy process can yield immediately.

- **FIFO** serves the oldest eligible packet. Use
  [FIFOServer](../ns/scheduler/fifo.py) for marking or link control and
  the one-event [Port](../ns/port/port.py) for a plain FIFO.
- **SP** serves larger priorities first. Equal priorities share one FIFO,
  even across classes. A persistent high-priority backlog can starve others.
- **DRR** scans a fixed class order. When the cursor wraps, each class
  with too little credit for its first packet gains
  `floor(max(1500, mtu_bytes) * weight / min_weight)` bytes.
  Selection spends credit and clears any remainder when the class empties.
  [Jumbo packets](../tests/scheduler/test_drr.py) can need several rounds,
  which consume no simulation time.
- **WRR** grants each class up to `weight` packets per visit. The scheduler
  moves on when the class is empty or its allowance is spent. With unequal
  packet sizes the [packet shares](../tests/scheduler/test_wrr.py) can differ
  from the byte shares. Both round-robin disciplines visit integer classes
  in increasing order and named classes in dictionary order.
- **WFQ** serves the smallest exact finish tag, with admission order breaking
  ties. A packet of `L` bytes gets `max(V, previous_finish) + 8*L/weight`.
  The fluid clock `V` advances by the bits that the link can send in the elapsed
  time, even while a pause stops it, divided by the sum of weights of classes
  whose last finish exceeds `V`. Each time it reaches a finish, the sum changes. In the
  [five-class example](../tests/scheduler/test_wfq.py), class 0 still has
  fluid work after its packet leaves, and class 4 beats class 3.
- **Virtual Clock** uses `max(now, previous_tag) + 8*L*vtick` with `vtick`
  in seconds per bit. A future tag never delays an otherwise idle link.
  The [forwarding rule](../tests/scheduler/test_virtual_clock.py) omits
  monitoring feedback, synchronization and the paper's overflow policy.

The [scalar replay](../tests/scheduler/test_days_scalar.py) checks SP, DRR,
WRR and WFQ at every switch port. The [full-network check](exact.md)
compares all three packet CSVs against the
[Days scalar fixtures](../tests/reference/days/README.md). These fixtures
pin a newer revision than the older CPU traces. Virtual Clock has no Days
counterpart.

To share one buffer across stages, set `zero_downstream_buffer=True` on the
owner and `zero_buffer=True` on its consumer. The owner retains each packet
until the final consumer releases that exact object, even after reordering.
Every scheduler and shaper can stand anywhere in such a chain, with both flags in
the middle. A `Port`, `REDPort` or switch output can only come first. A consumer
that lacks its flag raises a `ValueError`. If the owner lacks its flag, there is
no error, but its limit covers just its own stage.

To limit the whole chain, use the `qlimit` of a `Port` or `REDPort`, or the
`buffer_size` of a switch. A `waiting_limit` counts only the packets waiting for
the link of its own stage.

A custom consumer calls [`remove_packet`](../ns/utils/retained_store.py)
with `upstream_store` and `packet`, then calls `upstream_update(packet)`.
Behind a port, switch or scheduler, `remove_packet` returns the packet
immediately. Behind a shaper it returns a SimPy get event, which you can ignore.
The [composition tests](../tests/scheduler/test_composition.py)
show how to connect pairs of disciplines.

[FairPacketSwitch](../ns/switch/fair.py) uses one scheduler
per output. The buffer counts residents from admission through the last
stage's transmission.
Connect `ports[i].out` and use `ServerMonitor` on `ports[i]` for per-class
waiting counts. The `PortStats` at `egress_ports[i]` exposes resident counts
and drops without keeping a second copy of the queue.
On a scheduled output, `PortMonitor` on these counters includes service even
with its default settings. For example, with one packet waiting and one in
service, the monitors report one waiting and two resident packets.

A switch output can be extended in the same way, and `buffer_size` then covers
all its stages. Insert or remove an earlier stage while the buffer is empty
and the scheduler is idle. To add a scheduler before the one in the switch,
give it both flags, set `egress_ports[i].out` to it and its `out` to `ports[i]`. This needs
an output with a scheduler, as in `FairPacketSwitch`. To add one
after it, set `ports[i].zero_downstream_buffer = True` before any packet arrives.
Give the new stage `zero_buffer=True`, set `stage.out = ports[i].out`, then
`ports[i].out = stage`. The last stage frees the buffer when it finishes
sending, before propagation begins. A tap watching admission to a scheduled
output can also take the place of `egress_ports[i].out`. Its `put` must
forward `upstream_update` and `upstream_store` with the packet.

## Marking and link control

Each scheduler accepts `ecn` and either `pfc` or `credit`. With any of these
options, or `telemetry=True` for [HPCC](#hpcc), `SimplePacketSwitch` uses a
`FIFOServer` per output with the same counters as `FairPacketSwitch`. Otherwise
each output is a one-event `Port`. A queue rejection takes no buffer slot. Each
control message adds one arrival event, outside the data queue. A stopped link
finishes its current transmission, then schedules nothing until a packet can go.

Each option looks only at the packets waiting in its own stage. If stages
[share one buffer](#scheduling-choices), most packets wait at the slowest one:

- Give `ecn` to the slowest stage. A faster stage marks too few packets, or none.
- Give the same `pfc` to the slowest stage and to every scheduler before it, so
  that a pause travels back from stage to stage. If one lacks it, the pause never
  reaches the sender, and the shared buffer overflows.
- Give `credit` to every scheduler before the slowest stage, which returns the
  credits.

Shapers take none of these options. In such a chain, let a scheduler be the
slowest stage.

### ECN

[`ECNRamp(kmin, kmax, pmax, capacity, seed=0)`](../ns/scheduler/ecn.py)
uses the waiting bytes across all classes including the arriving packet,
excluding the packet in service. Its byte capacity replaces `waiting_limit`.
An exact fit is allowed. At depth `d` between the thresholds, the marking
probability is `pmax * (d - kmin) / (kmax - kmin)`. It is zero below
`kmin` and one at or above `kmax`. Use equal thresholds and `pmax=1`
for a step. For a port with an explicit `Origin`, the seed, the origin's
number and the transmission ID `uid` determine the draw, as in Days. Other
ports take successive draws from the ramp, so give each run a new `ECNRamp`
to repeat its marks.

As in Days, every data packet can acquire `ce`, including data from senders
that ignore ECN. This differs from RFC 3168 §5. ACKs, NACKs and CNPs consume
space and never acquire a mark. An earlier mark survives every downstream hop.

### Priority flow control

[`PFC`](../ns/scheduler/pfc.py) counts waiting bytes separately for each
incoming link and priority at each egress. For example, this link takes
1,000-byte packets from 8 Gb/s to 2 Gb/s without dropping them.

```python
import simpy
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC

env = simpy.Environment()
fast = FIFOServer(env, 8e9)
control = PFC(xoff=2000, xon=1000, buffer_capacity=5000, reverse_delay=36e-9)
fast.out = slow = FIFOServer(env, 2e9, waiting_limit=5, pfc=control)
slow.out = sink = PacketSink(env)
for i in range(10):
    fast.put(Packet(0, 1000, i))
env.run()
assert sink.bytes_received[0] == 10_000
```

Remove `pfc=control` and the queue drops two packets, delivering 8,000 bytes.

At or above `xoff` the receiver sends PAUSE. At or below `xon` it sends
RESUME. An arrival exceeding `buffer_capacity` drops before ECN marking.
Give three integers or three lists indexed by priority. A zero XOFF entry
disables that priority. By default the flow ID is the priority. A queue with
its own `flow_classes` needs `PFC(..., priority=...)`, because the sender has to
know which packets to hold. Use the same `pfc` object along the path.
All receivers holding a priority must resume it before transmission.
A paused priority also holds packets for other destinations. Other
priorities remain eligible, even within the same scheduling class.
DRR keeps unused bytes, WRR can end a visit, and WFQ retains finish tags
as its fluid clock advances. Days uses no refresh or expiry timer.

By default a switch monitors only other switches. Set `host_links=True`
on its PFC option to include [hosts](../ns/host/host.py). The card uses
flow IDs as priorities by default. For a custom priority function, give
the host the same option with `Host(env, rate, pfc=control)`. A pause
applies to the shared transmit queue, including TCP ACKs.

Only hosts and schedulers can be paused. When you wire links by hand, do not
put a plain `Port` or `SimplePacketSwitch` in front of a queue with PFC. The
PAUSE would go to the last host or scheduler before it. A `FIFOServer` works.

PFC counts whole bytes and rounds a fractional packet size up.
Both PAUSE and RESUME take 64 bytes at the upstream link rate plus
`reverse_delay` seconds of reverse propagation. For unequal input delays
pass a function of the upstream transmitter. With maximum frame size `F`
bytes, rate `R` bits/s, propagation delay `P` ns and total reverse control
delay `D` ns, Days requires this headroom for each active priority. `P` is the
delay of the incoming link, that is of the `Wire` from the paused sender to
this queue.

```text
buffer_capacity - xoff >= (F - 1) + ceil(R * (P + D) / 8e9) + F
```

Allow space for a frame already arriving, the traffic in flight before
the pause takes effect and a final frame. The queue and resident buffer
must also fit the contributions of all incoming links. ns.py checks
`0 <= xon < xoff <= buffer_capacity`. Size headroom when wiring the links.

### Link credits

Set [`Credit(initial_credits, unit_bytes, coalesce_units=1,
reverse_delay=0)`](../ns/scheduler/credit.py) on the transmitter of each link
**into a switch**. For a switch with mixed outputs use a list such as
`credit=[Credit(8, 512), None]`. The output to a host returns input credits but
spends none. Each transmitter gets its own pool shared by its classes. Pass
`credit=Credit(8, 512)` to `Host` for the first link. Use a scheduler as the
receiver.

Service spends `ceil(size / unit_bytes)` whole units. If the winner cannot
fit, the scheduler waits without spending a grant or searching for a
smaller packet. Starting service at the next queue frees the input units.
It returns them together when it has at least `coalesce_units` or the last
packet from that link leaves the waiting queue. A return takes the same
64-byte serialization and reverse propagation as a PAUSE.

Use lossless links. If a packet of a link with credits is lost on a wire, or
refused by a scheduler or its switch buffer, this raises a `ValueError`, since its
credits could never return. A plain `Port` drops it without an error. If credits
are set on an output that leads to a sink, or to a plain `Port` with no scheduler
behind it, nothing returns them, and the run ends early without an error.

Each pool must fit its largest packet. For each receiving queue, allow at least the sum of incoming pools in packets,
or that sum times `unit_bytes` for ECN byte capacity. Leave the resident
buffer unbounded or include room for service. Cyclic dependencies can
deadlock. The simulator does not detect them.

## Congestion control and transport

A [`TCPPacketGenerator`](../ns/packet/tcp_generator.py) sends a `Flow` to a
`TCPSink`. It takes its congestion control as an object, one per flow: `TCPReno`
from `ns.flow.cc`, `TCPCubic` from `ns.flow.cubic` or `DCTCP` from
`ns.flow.dctcp`. Their `mss` and `cwnd` are in bytes. `mss` defaults to 512 and
so does the `cwnd` of Reno, which does not follow `mss`, so give both, as in
`TCPReno(mss=1000, cwnd=2000)`. CUBIC starts with at least one segment, and DCTCP
with two by default. `ssthresh` defaults to 65,535 bytes.

```python
import simpy

from ns.flow.cubic import TCPCubic
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port

env = simpy.Environment()
a, b = Host(env, 8e9), Host(env, 8e9)
port = Port(env, 1e9, qlimit=20)
a.out, port.out, b.out = port, b, a

b.receivers[0] = sink = TCPSink(env, host=b)
TCPPacketGenerator(env, Flow(0, "a", "b", size=100_000), TCPCubic(mss=1000, cwnd=2000), host=a)
env.run()
print(sink.bytes_delivered, port.packets_dropped)
```

By default all data is ready at the start. To let the application write over
time, give the `Flow` an `arrival_dist`, which returns the seconds between writes,
and a `size_dist`, which returns the bytes per write.

Reno counts newly acknowledged bytes and halves actual flight on loss. CUBIC uses
a billion units per MSS, floors K to integer nanoseconds and retains `beta=0.7`
of flight by default, with a two-segment threshold floor. It uses Reno slow start
without HyStart++. The [reference tests](../tests/flow/test_days_tcp_reference.py)
compare TCP in ns.py with seven recorded Days runs, including loss recovery.
Every value must be equal.

DCTCP sets `ect` on data and retries. A queue with an [`ECNRamp`](#ecn) can
mark `ce`; give it equal thresholds and `pmax=1` for the step that DCTCP
expects. The sink copies that packet's mark to `ece` on its ACK, even for
duplicates and out-of-order arrivals. ACKs have `ect` clear. DCTCP tracks the
marked byte fraction and can cut its window once when an observation window
closes. Reno and CUBIC ignore marks.

The [TCP timing contract](tcp_timing.md) explains when a sender transmits, what
the receiver acknowledges, loss recovery, RTT and RTO, and what the models leave
out.

### RoCE Go-back-N

The [incast example](../examples/roce.py) connects eight senders to one
receiver. Each flow has a [sender](../ns/packet/roce_generator.py) and a
[sink](../ns/packet/roce_sink.py). Give the sender a `Flow` with a positive
byte size and optional start time in seconds. Pass `sink=` to register both
endpoints by flow ID and check their settings. Connect the hosts' `out`
links for data and returning ACKs. Yield `sender.action` to wait until the
last byte is acknowledged.

The card finishes its current frame, then considers arrivals and timers
at that instant before choosing again. Eligible RoCE ACKs, NACKs and CNPs go first
in order of enqueue time, flow ID and transmission ID. The remaining turns
go to waiting senders in registration order, skipping paused priorities.
All ordinary packets, including TCP ACKs, take one place after the senders.
If the chosen frame needs more link credits, the card waits. With a custom
PFC classifier, pass its data priority as `priority=` to the sender. The
classifier can use `packet.is_roce_control` to assign replies a different
priority.

The sender builds a frame only on its turn. By default it paces at the
host's link rate. Pass `cc=` to use [HPCC](#hpcc) or [DCQCN](#dcqcn).
A turn is due one full MTU (plus any telemetry) at `rate` bits/s after
the previous start. Changing `rate` preserves a waiting turn or pending
tick. When the tick fires, the sender checks the rate again.
Like Days, this model of InfiniBand reliable connections uses byte offsets
as packet sequence numbers (PSNs). A frame starting at `packet.packet_id`
contains up to `mtu` remaining bytes. Each retry gets a fresh `uid`.
The sender may start a frame while `next_psn - snd_una < window`, even if
the frame crosses the window. Zero removes the limit.

Only in-order frames advance `sink.bytes_delivered`. The sink sends an ACK
every `ack_every_packets` frames (default 1) and at the final byte. A gap
elicits a NACK for the missing byte. Repeated NACKs for that same byte must
be at least `nack_interval` seconds apart (default 500 µs). A duplicate
elicits an ACK unless `duplicate_ack=False`. Every reply resets the count,
uses `ack_size` bytes (default 64) plus any telemetry and echoes the
triggering attempt's send time and CE bit. Fixed-rate senders ignore the echo.

A NACK or timeout restarts transmission at the first unacknowledged byte.
The fixed timeout `rto` starts with the first outstanding frame and restarts
on progress, a current NACK or a timeout. Set `rto=0` for NACK-only recovery.
Then the window must reach the first ACK, and losing the final packet or
ACK can leave the flow incomplete. Disabling duplicate ACKs also requires
`rto=0`, since a repeated final packet would receive no reply.

### HPCC

High Precision Congestion Control (HPCC) uses in-band telemetry (INT).
Turn it on once with `telemetry=True` and give each sender its own
[controller](../ns/flow/hpcc.py). Here four sources send to host 5 over
one 8 Gbit/s switch output. The waiting queue falls from 22 packets at
10 µs to one at 100 µs while all four flows are active.

```python
import networkx as nx
import simpy

from ns.flow.flow import Flow
from ns.flow.hpcc import HPCC
from ns.packet.roce_generator import RoCEPacketGenerator
from ns.packet.roce_sink import RoCESink
from ns.topos.network import Network

env = simpy.Environment()
graph = nx.star_graph(5)
graph.nodes[0]["type"] = "switch"
graph.add_nodes_from(range(1, 6), type="host")
net = Network(env, graph, rate=8e9, delay=1e-6, telemetry=True)
for src in range(1, 5):
    net.route(src, [src, 0, 5])
    flow = Flow(src, src, 5, size=128_000)
    sink = RoCESink(env, host=net.hosts[5], size=128_000)
    cc = HPCC(base_rtt_ns=6160, max_rate=8e9, ai_bytes=100, int_bytes_per_hop=8)
    RoCEPacketGenerator(
        env,
        flow,
        host=net.hosts[src],
        mtu=1000,
        rto=100e-6,
        cc=cc,
        sink=sink,
    )

queue = net.ports[0, 5]
for us in (10, 20, 50, 100, 300, 500):
    env.run(until=us * 1e-6)
    print(us, "us,", queue.total_packets(), "packets waiting")
env.run()
```

Supply the unloaded round trip in nanoseconds and the maximum rate in
bits/s. Here a byte takes 1 ns on each link. Two links each way carry a
1,008-byte frame and a 72-byte ACK. With four 1,000 ns propagation delays
the round trip is 6,160 ns.
Call `net.route` before creating the sender so it can reserve the full INT
space on every attempt. For hand-wired links, enable `telemetry=True` on
each switch or scheduler and give `Flow` a `path` including both hosts
when charging INT bytes. The default charge is zero.

Each switch appends to `packet.hops` when service starts. A stamp gives
bytes still waiting, time in ns, wire bytes sent before this frame across
all flows, link rate in bits/s and link ID. ACKs and NACKs carry the data
stamps back. A stamp counts only the packets waiting at the stage that writes
it. If several stages [share one buffer](#scheduling-choices), let the slowest
one stamp, and only that one.
`sink.bytes_received` counts wire bytes including retries.
Only in-order payload advances `sink.bytes_delivered`. Sequence numbers
and the window count payload bytes.

HPCC sets `sender.window` and `sender.rate` from the busiest link, following
Li et al. (SIGCOMM 2019, Algorithm 1). ECN marks play no part in this
calculation. Use Go-back-N and leave `window`, `variable_window` and `rate`
unset. The additive step defaults to one MTU. `min_rate` defaults to 100 Mbit/s,
or to `max_rate` if that is lower. On slower links set a smaller one, or the
window cannot shrink.
With `rto=0`, even the minimum window must reach the next ACK. As in Days,
a tick stays fixed up to one base RTT ahead. It checks the rate again
when it fires. A pause consumes pacing time, so a sender can resume
immediately without accumulating a burst.

### Swift

[Swift](../ns/flow/swift.py) adjusts two windows in packets. One follows
the round-trip delay through the network, the other the fill of the
receiver's buffer. The smaller window governs the [sender](../ns/packet/swift.py).
Here a host sends at 8 Gbit/s into a 4 Gbit/s switch output. The target
is 8,000 ns plus 1,000 ns for each of the two forward links. The smoothed
delay reaches 31,777 ns at 80 µs and falls to 10,018 ns at 200 µs.

```python
import simpy

from ns.flow.flow import Flow
from ns.flow.swift import Swift
from ns.host.host import Host
from ns.packet.roce_sink import SwiftSink
from ns.packet.swift import SwiftRoCE
from ns.scheduler.fifo import FIFOServer

env = simpy.Environment()
a, b = Host(env, 8e9), Host(env, 8e9)
queue = FIFOServer(env, 4e9)
a.out = queue
queue.out = b
b.out = a

flow = Flow(0, 0, 1, size=256_000, path=[0, "switch", 1])
cc = Swift(initial_cwnd=16, base_target_ns=8000)
sink = SwiftSink(env, host=b, size=256_000, rx_service_rate=8e9)
sender = SwiftRoCE(env, flow, host=a, mtu=1000, rto=100e-6, cc=cc, sink=sink)

for us in (20, 50, 80, 100, 200, 300, 400):
    env.run(until=us * 1e-6)
    print(us, "us,", cc.smoothed_delay_ns, "ns of fabric delay,", queue.total_packets(), "waiting")
env.run()
assert sender.snd_una == sink.bytes_delivered == 256_000
```

Give each flow its own controller and sink. The target counts the links on
the way to the receiver. After `net.route` on a `Network` the sender knows
their number. Without it, include both hosts in `flow.path`, or set
`Swift(hops=...)`. With none of these, it assumes one link. `base_target_ns`
defaults to 25,000, and `flow_scale_ns` to 0, which is off. A small window can earn up to
`flow_scale_ns` extra delay. Read the current target in `cc.target_delay`.

Both cards stamp the start of transmission. On each reply the sender
subtracts the time the reply waited at the receiver from the raw RTT.
Serialization in both directions counts. So does time in **every** stage
of a [shared buffer chain](#scheduling-choices). Keep the usual
`zero_downstream_buffer` and `zero_buffer` connections. The last stage
releases the space. Swift needs no switch telemetry and ignores ECN.

The receiving card drains at `rx_service_rate` bits/s (default 100 Gbit/s).
It reserves a slot and the frame's bytes even for duplicates and gaps.
If either pool would overflow, it refuses the frame and sends a resource
NACK. `rx_bytes` must hold at least one full frame. The default
is `rx_packets` (64) times the MTU. Read `sink.used_packets` and
`sink.used_bytes` for current occupancy. If an arrival and a drain share a
nanosecond, the arrival goes first. The card catches up on arrivals and reads
without scheduling drain events. Each admission and release updates two
moving averages. The fuller pool determines `sink.rx_level` from 0 to 31.
Both averages, the RTT and the fabric delay share `ema_alpha` (default 0.25).

The sender rounds `cc.cwnd` down to a whole number of packets. Below one
it sends one at a time, spacing starts by `cc.gap` ns. A scheduled tick
waits for the full gap, then checks it again. Like Days, Swift uses
Go-back-N. Its single timer runs only while frames are in flight. On
expiry it sets the next timeout to twice the smoothed RTT, with `rto`
in seconds as a floor. The first timeout in a row can cut the fabric
window and the fifth puts it at its minimum. With `rto=0`, a lost frame
or an ACK cadence larger than the window can stall a flow.

### RoCE selective recovery

In this example a slow port with room for two packets drops the third
frame, starting at byte 200. The receiver buffers the fourth frame, so
the sender repeats only the third.

```python
import simpy

from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.roce_generator import SelectiveRoCE
from ns.packet.roce_sink import SelectiveRoCESink
from ns.port.port import Port

env = simpy.Environment()
a, b = Host(env, 8e9), Host(env, 8e9)
port = Port(env, 4e9, qlimit=2)
a.out, port.out, b.out = port, b, a

sink = SelectiveRoCESink(env, host=b, size=400, mtu=100, reorder_packets=4)
flow = Flow(0, 0, 1, size=400)
sender = SelectiveRoCE(env, flow, host=a, sink=sink, rto=1e-6)
frames = []
sender.on_frame = frames.append
ok = env.run(until=sender.action)
print(ok, port.packets_dropped, [p.packet_id for p in frames])
# True 1 [0, 100, 200, 300, 200]
```

Use one [sender](../ns/packet/roce_generator.py) and one
[receiver](../ns/packet/roce_sink.py) per flow. The sender takes
the MTU and `reorder_packets` (1 to 32,640, default 64) from the sink.
Both the packet limit and the optional byte `window` apply to new data.
The card paces repairs like new data, even with [DCQCN](#dcqcn), but
repairs can cross both limits.

The sink remembers up to one window starting at the first missing frame.
It also acknowledges duplicates up to one window behind. Arrivals outside
those bounds get no reply. All arrivals count in the sink statistics.
Only contiguous data advances `bytes_delivered`. Each ACK (at least 32
bytes) reports this byte count, the triggering PSN and its CE bit, and
which frames arrived in a slice of up to 64 positions beyond the gap.
Late ACKs can fill gaps in the sender's record. They never undo an ACK.

Like Days, this adapts Ultra Ethernet 1.0.2 selective retransmission to
RoCE with one fixed positive `rto` in seconds per flow and no packet
trimming. The first outstanding frame starts the timer. On timeout the
sender queues missing frames in order, skipping any acknowledged before
their turn. Cumulative progress resets the timer and retry count.
Each timeout counts as a retry even if the card is paused. After
`retry_limit` retries (default 3) without progress, the next timeout sets
`sender.exhausted`. Yielding `sender.action` gives `False` on exhaustion and
`True` on the final ACK. Check `sender.retransmissions` for the number of
repairs that actually started transmission.

### DCQCN

Give each sender its own [controller](../ns/flow/dcqcn.py) with
`cc=DCQCN(max_rate=host.rate)`. Switch ports need `ecn=ECNRamp(...)` to
mark packets, or DCQCN never slows down. Its rate never falls below `min_rate`,
100 Mbit/s by default. On slower links set a smaller `min_rate`, or marks cannot
slow the flow.

In this incast, two 8 Gbit/s senders share one 8 Gbit/s switch port. At
4,000 queued bytes the port starts marking packets. The sink returns a
64-byte congestion notification packet (CNP) for each mark.

```python
import simpy
from ns.demux.fib_demux import FIBDemux
from ns.flow.dcqcn import DCQCN
from ns.flow.flow import Flow
from ns.host.host import Host
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer

env = simpy.Environment()
hosts = {i: Host(env, 8e9) for i in range(2)}
dst = Host(env, 8e9)
dst.out = FIBDemux(ends=hosts)  # Route each CNP back by flow ID.
sink = DCQCNSink(env, host=dst)
ramp = ECNRamp(kmin=4000, kmax=4000, pmax=1, capacity=64_000)
port = FIFOServer(env, 8e9, ecn=ramp)
port.out = dst
for fid, host in hosts.items():
    host.out = port
    flow = Flow(fid, fid, "dst", size=32_000)
    DCQCNSource(env, flow, DCQCN(host.rate), host=host, mtu=1000, sink=sink)

env.run()
print("Bytes per flow", dict(sink.bytes_received), "CNPs", sink.cnps_sent)
```

[`DCQCNSource`](../ns/packet/dcqcn_source.py) earns credit at the current
rate from the first tick, sends at most one packet per tick and carries
unused credit forward. By default a tick lasts one MTU at `cc.max_rate`,
rounded up to whole nanoseconds. A longer `pacing_interval` in seconds
caps throughput at `8 * mtu / pacing_interval` bits/s. The source never
retries losses. It freezes its rate and completes `action` when it queues
the last packet or reaches its last allowed tick.

The [Days comparison](exact.md) passes the scenario's pacing interval
explicitly, using 1 µs if the scenario omits it. The controller defaults
match Days, with a 900 µs rate increase timer and one fast-recovery stage.
Zhu et al. (SIGCOMM 2015) use 55 µs and five stages. `DCQCNSink` defaults
to a CNP for every marked packet. Set `cnp_interval=50e-6` for the
paper's limit of one per 50 µs per flow.

A RoCE sender with DCQCN uses ECN echoes on ACKs and NACKs in place of CNPs, even
on stale replies. The final ACK freezes the controller before any tied
timer fires. With `variable_window=True`, the sender scales a positive
`window` by the current rate divided by the maximum rate, rounding down
to whole bytes with a minimum of one.

## Collective transfers

The [AllReduce example](../examples/allreduce.py) runs a [message
schedule](../ns/collectives/) with [`Collective(net, messages,
hosts)`](../ns/collectives/runner.py). List the network's host labels in rank
order. Every message between two hosts takes the same shortest path, and its
replies follow the reverse path. A collective uses neither ECMP nor spraying.
Use distinct ranges of flow IDs for successive or concurrent calls. Each ID is
`first_flow + message.id`, with `first_flow=0` by default. For a Days replay,
create the collectives in flow order so each host reserves packet IDs in the
same order.

As in Days, a rank waits for the final ACK of each send in `message.after`
and the last in-order byte of each incoming message in that list. It can
then start immediately, even if other ranks are still busy. Yield
`run.received[i]` or `run.acked[i]` for either time in seconds. After
`env.run(until=run.done)`, `run.completion_time` gives the time of the last
ACK. A second collective that starts at `done` therefore waits for all
ranks. Use a SimPy timeout between calls for computation. To reproduce a
Days start marker, `compute=1e-9` gives each rank a one-nanosecond timer
with its own packet ID.

The default is TCP Reno with a 1,000-byte MSS and a two-segment initial
window. Pass `tcp=pair` or `roce=pair` to choose the endpoints. The
[factory](../tests/collectives/test_runner.py) takes a routed `Flow` and
the source and destination `Host` objects and returns a sender and sink.
RoCE reserves card positions in flow order. TCP opens each connection
when its message is ready.

## NVLink on a rail fabric

Pass the rail graph to `Network` once. With `nvlink=NVLink(rate, delay)`,
`Collective` reads each participating host's `server` attribute from
`net.graph` when it starts. Give the NVLink rate in bits per second and the
delay of one hop in seconds. Omit `nvlink` to route every message through
the network.

Here the GPUs reduce and scatter locally, exchange blocks over TCP between
servers, then gather locally.

```python
import simpy
from ns.collectives import hierarchical_all_reduce
from ns.collectives.nvlink import NVLink
from ns.collectives.runner import Collective
from ns.topos import rail
from ns.topos.network import Network

env = simpy.Environment()
graph = rail.build(4, gpus_per_server=2, nics_per_asw=2, psws=1)
net = Network(env, graph, rate=8e9, delay=100e-9)
messages = hierarchical_all_reduce(4, 2000, gpus_per_server=2)
run = Collective(net, messages, range(4), nvlink=NVLink(32e9, 25e-9))
env.run(until=run.done)
print(run.completion_time)  # 4.06e-06 seconds
```

Pass the original schedule object to `Collective` because copying its messages
into a plain list loses the collective's NVLink timing rules.

NVLink adds two propagation delays, serialization at the sender and
serialization of one packet of up to `mtu` bytes at the switch (default
1,000). For all-to-all, `model="port"` (the default) assumes equal sizes and
multiplies each message size by the sender's local send count. For unequal
sizes, `model="load"` uses the larger of the sender's outgoing and receiver's
incoming byte totals on that server.

For a local message, `run.started[i]` gives the release time. The sender's
`acked[i]` fires before `received[i]` by the shortest delay for that directed
pair of GPUs minus 1 ns. As in Days, this counts all collectives of the run.
Pass them the same `NVLink` object and create them before the run starts.
Arrivals precede tied sender timers.
`done` waits for both ends. As in Days, a ring entirely on one server uses
one timer per rank. Its messages share the rank's finish time and have no
individual releases.

For NVLS on one server, use `nvls_all_reduce(2, 2000, head=0, reduce=37e-9)`
with hosts `[0, 1]`. The head models the NVSwitch. After all contributions
arrive, it spends `reduce` seconds and serializes the stripe once for all
recipients. Stripes at the same head share its port. The default is zero
seconds in ns.py. For a Days replay, pass its positive `reduce_ns` in seconds.

## RED, shaping, sources, and real traffic

### Sources

`ConstantSource(host, packet_size, interval)` sends packets of one size at a
fixed interval through a host. It stops once at least `size` bytes are sent. Every
packet has the full `packet_size`, so `size=2500` with 1,000-byte packets sends
3,000 bytes. Its `finish` is exclusive.

`DistPacketGenerator` draws sizes and intervals from functions that you supply.

Distribution sources emit first at their initial delay; subsequent intervals
are finite and nonnegative, and zero permits same-time bursts. A finite byte
budget shortens the final packet exactly. Its `finish` is exclusive.
[`TracePacketGenerator`](../ns/packet/trace_generator.py) reads lines of
`flow_id packet_id time size`, or `packet_id time size` if you pass `flow_id`.
Its times are relative to the start of the source, nondecreasing, and keep file
order on ties. Its `finish` is exclusive too.
An unbounded callable source must eventually advance time and bytes as needed.
Flow streaming helpers retain future arrivals across polls. MAP/BMAP helpers
validate balanced transition tables and use stationary-time initialization;
Pareto on/off helpers use seconds and a bit-budget endpoint for packet bursts.
The [Pareto iterator](../ns/utils/generators/pareto_onoff_generator.py) starts
with an off interval. `DistPacketGenerator` sends its first packet before
drawing that interval, so the initial off period delays the second packet.

### RED and shapers

On every arrival, [`REDPort`](../ns/port/red_port.py) updates its exponentially
weighted average of the packets or bytes in the port. A packet that leaves at that
same instant still counts. A capacity drop updates the average without consuming a
random draw. RED drops at or above the maximum threshold and draws independently
between thresholds. There is no count correction, ECN marking, or continuous idle decay. The
[RED tests](../tests/port/test_red_port.py) use explicit draws to check
thresholds and capacity limits.

The token buckets in [`TokenBucketShaper`](../ns/shaper/token_bucket.py) and
[`TwoRateTokenBucketShaper`](../ns/shaper/two_rate_token_bucket.py) begin full,
refill byte credit at their rate in bits/s divided by 8, and cap idle
credit. Single-rate tokens gate departures unless optional peak serialization
is enabled, when they gate serialization starts. Completed-packet windows can
then bunch and require a packetization allowance. Oversized packets wait for
the deficit and leave zero credit, relaxing the ordinary burst envelope for
that packet. Two-rate shaper colors describe head eligibility before a wait.
With PIR configured, only green consumes committed credit; yellow/red preserve
it. Without PIR, CIR gates all traffic: green consumes available committed
tokens, while yellow waits for its deficit and consumes the resulting credit,
leaving the committed bucket empty. These colors differ from arrival metering:
color-blind `TrTCM` colors immediately, preserves flow ID, and neither waits nor
drops. The [shaper tests](../tests/shaper/test_token_buckets.py) check burst
and rate limits as well as color decisions. The
[meter tests](../tests/utils/test_trtcm.py) check colors on arrival.

### Splitting, choosing and delaying

- [`Splitter`](../ns/utils/splitter.py) sends each packet to `out1` and a copy to
  `out2`.
- `NWaySplitter(N)` does the same for the `N` places of its list `outs`.
- [`RandomDemux`](../ns/demux/random_demux.py) picks an output for each packet at
  random, in proportion to the weights you give.
- [`FlowDemux`](../ns/demux/flow_demux.py) sends a packet to the output whose
  index is its flow ID, or else to `default`.
- [`Delayer`](../ns/utils/delayer.py) holds each packet for a uniform random time
  up to `max_delay` seconds, without letting one overtake another.

### Real traffic

`ProxyPacketGenerator` and `ProxySink` carry the payloads of real TCP and UDP
sockets through a simulated network, in a plain `simpy.Environment`. Call
`close()` on both when the run ends. The [proxy notes](proxies.md) explain flow
identity, timing, statistics and limits.

### An experiment to start with

For a finite teaching experiment, run
`uv run --locked python examples/composed_network.py`. Change one rate,
capacity, or class map at a time and compare packet order, exact delivered bytes,
and queue drain before interpreting aggregate throughput.
