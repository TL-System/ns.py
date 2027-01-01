# ns.py: A Pythonic Discrete-Event Network Simulator

This discrete-event network simulator is based on [`simpy`](https://simpy.readthedocs.io/en/latest/), which is a general-purpose discrete event simulation framework for Python. `ns.py` is designed to be flexible and reusable, and can be used to connect multiple networking components together easily, including packet generators, network links, switch elements, schedulers, traffic shapers, traffic monitors, and demultiplexing elements.

Use it to study packet timing, scheduling, queue occupancy, and congestion
control by connecting small components through `out` and `put(packet)`, or by
turning a NetworkX graph into hosts, switches and links with `Network`. A
simulation is one Python file. Times are in seconds, link rates in bits per
second and sizes in bytes. The models deliberately omit some production
protocol mechanisms; read about
[units, limits and results](https://days.sh/docs/nspy/building/units) and the page of a protocol before
interpreting results as TCP, WFQ or RED behavior. The
[list of protocols](https://days.sh/docs/nspy/protocols) shows what is here, and the
[changelog](CHANGELOG.md) what changed in version 0.7.0.

**Its results are identical to those of Days, byte for byte.** Days is a network
simulator written in Rust by the same author. For all
[41 protocols](https://days.sh/docs/nspy/protocols) that both have, the same scenario gives the same
record of every packet: when it left and reached each link, in which order, and
whether it was marked or dropped. So you can study a protocol in readable Python and
[check the run](#the-same-results-as-days-byte-for-byte) against a second simulator.

**One buffer for a queueing system made of several parts.** With `zero_downstream_buffer`, a
port, its shapers and its schedulers share one buffer: a packet keeps its place in the port
until the last stage has sent it, and one limit holds for all of them.

```python
port = Port(env, rate=0, qlimit=4, zero_downstream_buffer=True)
server = WFQServer(env, 8e6, weights=[1, 3], zero_buffer=True)
port.out = server
```

The port has rate 0 because it only holds the buffer, and the scheduler sends. Without the two
flags the packets wait in the scheduler, and the limit of the port never acts.
[`examples/shared_buffer.py`](examples/shared_buffer.py) shows the difference, and
[One buffer for several stages](https://days.sh/docs/nspy/building/shared-buffers) has the rules, also
for the schedulers of a switch.

**Parts of your own.** A [scheduler](https://days.sh/docs/nspy/building/own-components) or a
[congestion control](https://days.sh/docs/nspy/transport/own) of your own takes about ten lines.

The [documentation](https://days.sh/docs/nspy) is a book in eight chapters, with a figure for each
mechanism and a program for each feature.

## A first simulation

A client sends 1 MB to a server with TCP CUBIC, through one switch. Save this
as `first.py`:

```python
import networkx as nx
import simpy

from ns.flow.cubic import TCPCubic
from ns.flow.flow import Flow
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.topos.network import Network

# Two hosts and a switch between them. The second link is ten times slower.
env = simpy.Environment()
graph = nx.Graph()
graph.add_nodes_from(["client", "server"], type="host")
graph.add_node("switch", type="switch")
graph.add_edge("client", "switch")
graph.add_edge("switch", "server", rate=100e6)

# 1 Gbit/s unless the edge says otherwise, 10 µs of delay per link, and room for
# 100 packets per switch output.
net = Network(env, graph, rate=1e9, delay=10e-6, buffer_size=100)
net.route(0, ["client", "switch", "server"])

# One TCP CUBIC flow that sends 1 MB.
flow = Flow(0, "client", "server", size=1_000_000, start_time=0)
sink = net.hosts["server"].receivers[0] = TCPSink(env, host=net.hosts["server"])
sender = TCPPacketGenerator(env, flow, TCPCubic(), host=net.hosts["client"])

env.run()

queue = net.switches["switch"].egress_ports[net.port_numbers["switch", "server"]]
print(f"Delivered {sink.bytes_delivered} bytes in {sink.arrivals[0][-1] * 1000:.1f} ms")
print(f"The switch dropped {queue.packets_dropped} packets")
```

Run `python first.py` (see [Installation](#installation) first). It prints:

```text
Delivered 1000000 bytes in 80.2 ms
The switch dropped 27 packets
```

The `0` in `route`, `receivers`, `Flow` and `arrivals` is the flow ID.

## Installation

Install the latest release from PyPI:

```shell
pip install ns.py
```

Or install the current code from GitHub:

```shell
pip install git+https://github.com/TL-System/ns.py
```

Both need Python 3.14 or later, except 3.14.1.

### Local development with uv

Development uses Python 3.15. We also support Python 3.14, excluding 3.14.1
to match NetworkX's supported interpreter versions.

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) if it's not already on your machine.
2. Create a Python 3.15 virtual environment with the locked dependencies.

   ```shell
   uv sync --locked
   ```

3. Run commands through `uv run` so they pick up the synced environment. For example:

   ```shell
   uv run --locked python examples/basic.py
   ```

`uv sync --locked` installs `ns.py` in editable mode along with its runtime
dependencies, pytest, ruff, and ty. Format the code with
`uv run --locked ruff format`, then check it with `uv run --locked ruff check`
and `uv run --locked ty check`; CI runs all three (see
[Running tests](#running-tests)). Use `uv run --locked` for tests and
examples to keep the environment aligned with the checked-in lockfile. Use
`uv lock --upgrade` when refreshing packages, then review the lockfile and
re-run the checks below.
`uv build` builds the wheel and source distribution in an isolated build
environment.

## Current network components

A component takes packets through `put(packet)` and passes them to its `out`.
Each entry names the file that defines it. The [list of protocols](https://days.sh/docs/nspy/protocols)
says where to read about each.

### Packets and sources

* `Packet` ([`ns/packet/packet.py`](ns/packet/packet.py)): a simple representation of a network packet, carrying its creation time, size, packet id, flow id, source and destination.
* `Flow` ([`ns/flow/flow.py`](ns/flow/flow.py)): describes a flow for the TCP and RoCE senders: its end points, size, start and finish times.
* `DistPacketGenerator` ([`ns/packet/dist_generator.py`](ns/packet/dist_generator.py)): generates packets according to provided distributions of inter-arrival times and packet sizes.
* `TracePacketGenerator` ([`ns/packet/trace_generator.py`](ns/packet/trace_generator.py)): generates packets according to a trace file, with each row in the trace file representing a packet.
* `ConstantSource` ([`ns/packet/constant.py`](ns/packet/constant.py)): sends packets of one size at a fixed interval through a `Host`.
* `BMAP_generator` ([`ns/utils/generators/MAP_MSP_generator.py`](ns/utils/generators/MAP_MSP_generator.py)) and `pareto_onoff_generator` ([`ns/utils/generators/pareto_onoff_generator.py`](ns/utils/generators/pareto_onoff_generator.py)): inter-arrival times from a Markovian arrival process, and Pareto on/off traffic.
* `ProxyPacketGenerator` ([`ns/packet/proxy_generator.py`](ns/packet/proxy_generator.py)): forwards real TCP receive chunks or UDP datagrams into simulation packets whose sizes equal the received payload lengths.

### Transport and congestion control

* `TCPPacketGenerator` ([`ns/packet/tcp_generator.py`](ns/packet/tcp_generator.py)): models a cumulative-ACK TCP byte stream with configurable congestion control.
  See [TCP in detail](https://days.sh/docs/nspy/transport/tcp-timing) for the sender/receiver
  segmentation, retransmission, application-deadline, and timing contract.
* `TCPReno` ([`ns/flow/cc.py`](ns/flow/cc.py)), `TCPCubic` ([`ns/flow/cubic.py`](ns/flow/cubic.py)) and `DCTCP` ([`ns/flow/dctcp.py`](ns/flow/dctcp.py)): congestion control for `TCPPacketGenerator`. `CongestionControl` ([`ns/flow/cc.py`](ns/flow/cc.py)) is the base class for your own.
* `SackTCP` ([`ns/packet/tcp_sack.py`](ns/packet/tcp_sack.py)): a TCP sender with selective acknowledgments, which repairs several losses of one window at once. `SackSink` in the same file is its receiver.
* `BBR` ([`ns/flow/bbr.py`](ns/flow/bbr.py)): BBR version 3 for `SackTCP`, which measures the bandwidth and the round-trip time instead of filling the queue.
* `RoCEPacketGenerator` ([`ns/packet/roce_generator.py`](ns/packet/roce_generator.py)): sends a paced Go-back-N flow through a shared host card.
* `SelectiveRoCE` ([`ns/packet/roce_generator.py`](ns/packet/roce_generator.py)): a RoCE sender that retransmits only missing frames.
* `DCQCN` ([`ns/flow/dcqcn.py`](ns/flow/dcqcn.py)): sets the pace of a RoCE sender from ECN echoes.
* `DCQCNSource` ([`ns/packet/dcqcn_source.py`](ns/packet/dcqcn_source.py)): a paced source that slows down on the congestion notifications of a `DCQCNSink`.
* `HPCC` ([`ns/flow/hpcc.py`](ns/flow/hpcc.py)): sets the window and pace of a RoCE sender from switch telemetry.
* `SwiftRoCE` ([`ns/packet/swift.py`](ns/packet/swift.py)), with its controller `Swift` ([`ns/flow/swift.py`](ns/flow/swift.py)): a RoCE sender that reacts to delay and to the buffer fill at a `SwiftSink`.
* `PLB` ([`ns/flow/plb.py`](ns/flow/plb.py)): moves a `SwiftRoCE` flow off a congested path by changing its flow label.
* `FalconRoCE` and `FalconSink` ([`ns/packet/falcon.py`](ns/packet/falcon.py)), with the rules in `Falcon` ([`ns/flow/falcon.py`](ns/flow/falcon.py)): both ends of Falcon, which repeats only lost packets.
* `NSCC` ([`ns/flow/nscc.py`](ns/flow/nscc.py)): sets the window of a `SelectiveRoCE` sender from ECN marks and queueing delay.

### Sinks

* `PacketSink` ([`ns/packet/sink.py`](ns/packet/sink.py)): receives packets and records delay statistics.
* `TCPSink` ([`ns/packet/tcp_sink.py`](ns/packet/tcp_sink.py)): receives packets, records delay statistics, and produces acknowledgements back to a TCP sender.
* `RoCESink` ([`ns/packet/roce_sink.py`](ns/packet/roce_sink.py)): accepts in-order bytes, acknowledges progress and reports gaps with NACKs.
* `SelectiveRoCESink` ([`ns/packet/roce_sink.py`](ns/packet/roce_sink.py)): keeps out-of-order frames for a `SelectiveRoCE` sender.
* `SwiftSink` ([`ns/packet/roce_sink.py`](ns/packet/roce_sink.py)): the receiver of a `SwiftRoCE` sender.
* `DCQCNSink` ([`ns/packet/dcqcn_source.py`](ns/packet/dcqcn_source.py)): the receiver of a `DCQCNSource`.
* `ProxySink` ([`ns/packet/proxy_sink.py`](ns/packet/proxy_sink.py)): forwards simulated payloads to a real TCP or UDP server and returns responses through the simulation; see [Emulation mode](https://days.sh/docs/nspy/emulation) for timing and lifecycle.

### Hosts, ports and links

* `Host` ([`ns/host/host.py`](ns/host/host.py)): the network card that the flows of one host share, with one transmit queue.
* `Port` ([`ns/port/port.py`](ns/port/port.py)): an output port on a switch with a given rate and buffer size (in either bytes or the number of packets), using the simple tail-drop mechanism to drop packets.
* `REDPort` ([`ns/port/red_port.py`](ns/port/red_port.py)): an output port that drops packets with the Random Early Detection (RED) mechanism.
* `Wire` ([`ns/port/wire.py`](ns/port/wire.py)): a network wire (cable) that carries the propagation delay and can lose packets. Its delay is a number of seconds, `Wire(env, 5e-6)`, or a function (a distribution) that gives one delay per packet. Use a number for a fixed delay: it is faster, because a port, host or scheduler can then book the arrival at the far end ahead, which saves one event per packet (see [booking ahead](https://days.sh/docs/nspy/building/links#booking-ahead)). There is no need to model the bandwidth of the wire, as its upstream `Port` or scheduler does that.

`Port`, `Host` and the schedulers have no propagation delay of their own. The wire after them has it:

```python
port.out = wire = Wire(env, 5e-6, origin=port.origin)
wire.out = sink  # the next component
```

`origin=port.origin` marks the wire as this port's own. Without it the wire works too, but nothing is booked ahead.

### Link control

* `PFC` ([`ns/scheduler/pfc.py`](ns/scheduler/pfc.py)): priority flow control. A long queue pauses the sender before it.
* `Credit` ([`ns/scheduler/credit.py`](ns/scheduler/credit.py)): hop-by-hop credits. A sender sends only what the receiver has room for.

Both are settings that you give to a scheduler, a switch or a `Network`.

### Schedulers

* `FIFOServer` ([`ns/scheduler/fifo.py`](ns/scheduler/fifo.py)): first in, first out, for FIFO ports that need marking or link control.
* `SPServer` ([`ns/scheduler/sp.py`](ns/scheduler/sp.py)): a Static Priority (SP) scheduler.
* `WFQServer` ([`ns/scheduler/wfq.py`](ns/scheduler/wfq.py)): a Weighted Fair Queueing (WFQ) scheduler.
* `DRRServer` ([`ns/scheduler/drr.py`](ns/scheduler/drr.py)): a Deficit Round Robin (DRR) scheduler.
* `WRRServer` ([`ns/scheduler/wrr.py`](ns/scheduler/wrr.py)): a Weighted Round Robin (WRR) scheduler.
* `VirtualClockServer` ([`ns/scheduler/virtual_clock.py`](ns/scheduler/virtual_clock.py)): a Virtual Clock scheduler.

A `flow_classes` function maps packets to classes, for scheduling by class rather than by flow.

### Switches, demultiplexers and routing

* `SimplePacketSwitch` ([`ns/switch/switch.py`](ns/switch/switch.py)): a packet switch with a FIFO bounded buffer on each of the outgoing ports.
* `FairPacketSwitch` ([`ns/switch/fair.py`](ns/switch/fair.py)): a packet switch with a bounded buffer and an SP, DRR, WRR, WFQ or Virtual Clock scheduler on each of the outgoing ports.
* `FlowDemux` ([`ns/demux/flow_demux.py`](ns/demux/flow_demux.py)): a demultiplexing element that splits packet streams by flow ID.
* `FIBDemux` ([`ns/demux/fib_demux.py`](ns/demux/fib_demux.py)): a demultiplexing element that uses a Forwarding Information Base (FIB) to make packet forwarding decisions based on flow IDs.
* `RandomDemux` ([`ns/demux/random_demux.py`](ns/demux/random_demux.py)): a demultiplexing element that chooses the output port at random.
* `Splitter` ([`ns/utils/splitter.py`](ns/utils/splitter.py)): sends the original packet out of port 1 and a copy out of port 2.
* `NWaySplitter` ([`ns/utils/splitter.py`](ns/utils/splitter.py)): sends copies of the packet to *n* downstream elements.
* `shortest_path`, `all_shortest_paths`, `ecmp` and `fat_tree_ecmp` ([`ns/topos/routing.py`](ns/topos/routing.py)): choose paths, one per flow. `fat_tree_ecmp` uses the hash from `fat_tree_flow_hash` in the same file.
* `rail.ECMP` ([`ns/topos/rail.py`](ns/topos/rail.py)): the paths of a rail fabric, where data and replies can use different spines.
* `Network.spray` ([`ns/topos/network.py`](ns/topos/network.py)): spreads the packets of one flow across paths.
* `Network.route_by_label` ([`ns/topos/network.py`](ns/topos/network.py)): lets every switch choose among equal links by a hash of the flow label.
* `Network.route_adaptive` ([`ns/topos/network.py`](ns/topos/network.py)): lets every switch send each packet to a short queue among equal links (DRILL), in a network made with `adaptive=True`.

### Topologies and `Network`

* `Network` ([`ns/topos/network.py`](ns/topos/network.py)): turns a graph into hosts, switches and links. `Network(env, graph, rate, delay)` gives every link that rate and propagation delay, and an edge can override both. Each direction of a link is an output (a host, port or scheduler), `net.ports[u, v]`, followed by a `Wire`, `net.wires[u, v]`, also at delay zero, so you can put a stage between them (see [Network](https://days.sh/docs/nspy/building/network)).
* `fattree.build` ([`ns/topos/fattree.py`](ns/topos/fattree.py)), `leaf_spine.build` ([`ns/topos/leaf_spine.py`](ns/topos/leaf_spine.py)), `rail.build` ([`ns/topos/rail.py`](ns/topos/rail.py)), `torus.build` ([`ns/topos/torus.py`](ns/topos/torus.py)) and `dragonfly.build` ([`ns/topos/dragonfly.py`](ns/topos/dragonfly.py)): make the graphs of these topologies.
* `read_topo`, `generate_flows` and `generate_fib` ([`ns/topos/utils.py`](ns/topos/utils.py)): read a GraphML file, make random flows and fill forwarding tables, for scripts that wire their own switches.

### Collectives

* `ring_all_reduce` ([`ns/collectives/exchange.py`](ns/collectives/exchange.py)), `double_tree_all_reduce` ([`ns/collectives/tree.py`](ns/collectives/tree.py)), `all_to_all` ([`ns/collectives/direct.py`](ns/collectives/direct.py)) and others: list the messages of a collective. [Collectives](https://days.sh/docs/nspy/collectives/run) explains them all.
* `Collective` ([`ns/collectives/runner.py`](ns/collectives/runner.py)): runs a schedule over TCP or RoCE on a `Network`.
* `NVLink` ([`ns/collectives/nvlink.py`](ns/collectives/nvlink.py)): times the messages that stay inside one server.
* `RendezvousCollective` ([`ns/collectives/rendezvous.py`](ns/collectives/rendezvous.py)): runs a schedule in which each receiver sends a clear-to-send for every free buffer, as in NCCL.

### Shapers and markers

* `TokenBucketShaper` ([`ns/shaper/token_bucket.py`](ns/shaper/token_bucket.py)): a token bucket shaper.
* `TwoRateTokenBucketShaper` ([`ns/shaper/two_rate_token_bucket.py`](ns/shaper/two_rate_token_bucket.py)): a two-rate three-color token bucket shaper with both committed and peak rates/burst sizes.
* `TrTCM` ([`ns/utils/misc.py`](ns/utils/misc.py)): a two rate three color marker that marks packets as green, yellow, or red (refer to RFC 2698 for more details).
* `ECNRamp` ([`ns/scheduler/ecn.py`](ns/scheduler/ecn.py)): the setting with which a scheduler or switch marks packets that find a long queue.
* `Trim` ([`ns/scheduler/trim.py`](ns/scheduler/trim.py)): the setting with which the switches of a `Network` cut packets that find no room down to their headers, instead of dropping them.
* `Delayer` and `StackDelayer` ([`ns/utils/delayer.py`](ns/utils/delayer.py)): hold packets for a random time, or for the time to process them one by one, without reordering them.

### Monitors and traces

* `PortMonitor` ([`ns/port/monitor.py`](ns/port/monitor.py)): records the number of packets and bytes in a `Port`, or in a switch's `egress_ports[i]`. The monitoring interval follows a given distribution.
* `ServerMonitor` ([`ns/scheduler/monitor.py`](ns/scheduler/monitor.py)): records performance statistics in a scheduling server, such as `WFQServer`, `VirtualClockServer`, `SPServer`, `DRRServer`, or `WRRServer`.
* `Recorder` ([`ns/utils/recorder.py`](ns/utils/recorder.py)): records each packet's departures and arrivals on links, and writes them as CSV files. See [Monitors and traces](https://days.sh/docs/nspy/building/monitors#record-a-link-without-days).

## Current utilities

* `TaggedStore` ([`ns/utils/taggedstore.py`](ns/utils/taggedstore.py)): a sorted `simpy.Store` based on tags, for queues served in the order of a tag.
* `Timer` ([`ns/utils/timer.py`](ns/utils/timer.py)): a restartable one-shot timer, as used for retransmission timeouts.
* `to_ns` and `seconds` ([`ns/utils/schedule.py`](ns/utils/schedule.py)): convert between seconds and whole nanoseconds. `serialization_ns` in the same file gives the time to send a packet of some size at some rate.
* `Config` ([`ns/utils/config.py`](ns/utils/config.py)): a global singleton instance that reads parameter settings from a YAML configuration file. Use `Config()` to access the instance globally.

## Examples

Each example is one Python file. Run it from the root of this repository,
for example with `uv run python examples/pfc.py`. The text at its top says what the
example shows, mostly with a drawing of the network. The [list of examples](https://days.sh/docs/nspy/examples) also names the page that
explains each of them.

### First steps

* [`basic.py`](examples/basic.py): two sources and two wires that end in one sink.
* [`overloaded_switch.py`](examples/overloaded_switch.py): a port that is too slow for its source, and drops packets.
* [`constant_rate.py`](examples/constant_rate.py): which packets a full queue drops, at four rates.
* [`composed_network.py`](examples/composed_network.py): a TCP flow through a shaper, a small port and two wires.
* [`fattree.py`](examples/fattree.py): a fat tree with ten flows and a fair scheduler on every link.

### Traffic and links

* [`on_off_traffic.py`](examples/on_off_traffic.py): bursts that fill a queue at the same mean load.
* [`bursty_traffic_generation.py`](examples/bursty_traffic_generation.py): bursty arrivals from a Markovian process, as a chart.
* [`trace.py`](examples/trace.py): a recorded trace, sent again.
* [`lossy_wire.py`](examples/lossy_wire.py): a wire that loses and delays packets at random.
* [`mm1.py`](examples/mm1.py): the queue of random arrivals (M/M/1), sampled and compared with theory.
* [`split_and_choose.py`](examples/split_and_choose.py): one stream that is copied, sorted or split at random.
* [`delayers.py`](examples/delayers.py): packets that wait for a slow computer, and do not overtake.

### Parts of your own

* [`own_component.py`](examples/own_component.py): a link that fails, and a component with a process.
* [`own_scheduler.py`](examples/own_scheduler.py): a scheduler in ten lines: the shortest packet first.
* [`stop_and_wait.py`](examples/stop_and_wait.py): a transport in forty lines, with a `Timer`.
* [`earliest_deadline.py`](examples/earliest_deadline.py): a queue in an order of your own, with a `TaggedStore`.
* [`own_congestion_control.py`](examples/own_congestion_control.py): a congestion control of your own, beside Reno.

### Who goes first

* [`static_priority.py`](examples/static_priority.py): the important flow first.
* [`drr.py`](examples/drr.py): two flows that share a link 1 to 2, as charts.
* [`wfq.py`](examples/wfq.py): the same with weighted fair queueing.
* [`drr_jumbo.py`](examples/drr_jumbo.py): frames of 9,000 bytes beside ordinary ones.
* [`wrr.py`](examples/wrr.py): why counting packets is not fair to small ones.
* [`virtual_clock.py`](examples/virtual_clock.py): a flow that pays for an idle link that it used before.
* [`fair_packet_switch.py`](examples/fair_packet_switch.py): what a fair switch protects a flow from, and what not.

### One buffer for several stages

* [`shared_buffer.py`](examples/shared_buffer.py): why the limit of a port never acts, and `zero_downstream_buffer`.
* [`two_level_shares.py`](examples/two_level_shares.py): groups that share a link, and flows that share within a group.
* [`two_level_priority.py`](examples/two_level_priority.py): voice first, and data by weights.
* [`red_wfq.py`](examples/red_wfq.py): RED and tail drop in front of a fair scheduler.

### When a queue fills

* [`ecn.py`](examples/ecn.py): which packets ECN marks.
* [`trimming.py`](examples/trimming.py): packets cut down to their headers.
* [`pfc.py`](examples/pfc.py): a sender that is paused.
* [`credits.py`](examples/credits.py): a sender that needs credits.
* [`incast_side_by_side.py`](examples/incast_side_by_side.py): **Side by side:** a full queue, PFC, credits and trimming.
* [`token_bucket.py`](examples/token_bucket.py): a stream slowed down to half its rate.
* [`two_rate_token_bucket.py`](examples/two_rate_token_bucket.py): a stream with two rates, and the colours of its packets.
* [`trtcm.py`](examples/trtcm.py): a burst that is coloured green, yellow and red.

### Shapes and ways

* [`topologies.py`](examples/topologies.py): all builders: hosts, switches and longest ways.
* [`internet_topology.py`](examples/internet_topology.py): a real backbone from a file.
* [`shortest_path.py`](examples/shortest_path.py): a shortest path that is not the fastest.
* [`flow_ecmp.py`](examples/flow_ecmp.py): flows that collide on one link.
* [`fat_tree_ecmp.py`](examples/fat_tree_ecmp.py): the two choices on the way up a fat tree.
* [`rail_ecmp.py`](examples/rail_ecmp.py): a path for each message of a rail network.
* [`spraying.py`](examples/spraying.py): the four ways to spray packets.
* [`round_robin_spraying.py`](examples/round_robin_spraying.py): each packet on the next path in turn.
* [`adaptive_routing.py`](examples/adaptive_routing.py): **Side by side:** ECMP, spraying and adaptive routing.

### TCP

* [`tcp.py`](examples/tcp.py): the window of Reno, loss by loss.
* [`cubic.py`](examples/cubic.py): how CUBIC and Reno win back their windows.
* [`dctcp.py`](examples/dctcp.py): a queue that DCTCP keeps short.
* [`application_writes.py`](examples/application_writes.py): an application that writes now and then.
* [`sack.py`](examples/sack.py): ten losses, repaired one by one or together.
* [`bbr.py`](examples/bbr.py): BBR and CUBIC with a long queue and with random losses.
* [`tcp_side_by_side.py`](examples/tcp_side_by_side.py): **Side by side:** the queue under Reno, CUBIC, DCTCP and BBR.

### RDMA

* [`roce.py`](examples/roce.py): eight RoCE senders with ECN and PFC.
* [`selective_roce.py`](examples/selective_roce.py): how much is sent again after three losses.
* [`dcqcn.py`](examples/dcqcn.py): rates that fall and recover with DCQCN.
* [`dcqcn_source.py`](examples/dcqcn_source.py): a paced source without retransmission.
* [`hpcc.py`](examples/hpcc.py): a queue of one or two packets with HPCC.
* [`swift.py`](examples/swift.py): a window that follows the delay.
* [`plb.py`](examples/plb.py): a flow that leaves a full path.
* [`falcon.py`](examples/falcon.py): sixteen senders with Falcon.
* [`nscc.py`](examples/nscc.py): eight senders with NSCC and trimming.

### Collectives

* [`send_recv.py`](examples/collectives/send_recv.py): one message, from 1 kB to 1 MB.
* [`allreduce.py`](examples/allreduce.py): an AllReduce in a ring.
* [`broadcast.py`](examples/collectives/broadcast.py): a vector passed along a ring.
* [`reduce_scatter.py`](examples/collectives/reduce_scatter.py): sums that grow from rank to rank.
* [`all_gather.py`](examples/collectives/all_gather.py): blocks that go around a ring, or directly.
* [`all_to_all.py`](examples/collectives/all_to_all.py): everyone to everyone, on one switch and on two.
* [`expert_all_to_all.py`](examples/collectives/expert_all_to_all.py): the uneven traffic of a mixture of experts.
* [`double_tree.py`](examples/collectives/double_tree.py): trees against the ring, for small and large vectors.
* [`halving_doubling.py`](examples/collectives/halving_doubling.py): changing pairs against the ring, for 4 to 16 ranks.
* [`hierarchical.py`](examples/collectives/hierarchical.py): fewer bytes between servers.
* [`nvlink.py`](examples/collectives/nvlink.py): a message over NVLink and over the network.
* [`nvls.py`](examples/collectives/nvls.py): a switch that adds.
* [`clear_to_send.py`](examples/clear_to_send.py): a message that waits for free buffers.
* [`training_steps.py`](examples/training_steps.py): three training steps with one slow rank.

### Compare, repeat, configure

* [`record_and_compare.py`](examples/record_and_compare.py): a network built by hand, compared with Days.
* [`parallel_sweep.py`](examples/parallel_sweep.py): thirty-two runs on all cores.
* [`config_file.py`](examples/config_file.py): settings from a YAML file.

### Real traffic

* [`real_traffic/`](examples/real_traffic): real clients and servers that talk through a simulated network, described [below](#emulation-mode).
* [`benchmarks/fattree_tcp.py`](examples/benchmarks/fattree_tcp.py): a larger TCP workload on a fat tree, for timing the simulator.

## The same results as Days, byte for byte

Two simulators of one protocol usually differ in small ways: which of two packets
that arrive together goes first, or how a time is rounded. ns.py settles each of
these like Days, from which large parts of it are ported. Both write three CSV
files, and for the same scenario all bytes of them are equal:

* `departures.csv`: when each packet left each link, in nanoseconds.
* `arrivals.csv`: when it arrived, and whether it was admitted, dropped or delivered.
* `packets.csv`: its flow, size, route and congestion mark.

This holds for the queues and schedulers, ECN, PFC and link credits, TCP, RoCE and
its congestion controls, Falcon, routing and spraying, trimming, and the collectives. The
tests compare ns.py with the records of Days in 67 scenarios, on every change. You can do the same
without installing Days:

```shell
uv run --locked python scripts/compare_days.py tests/reference/days/swift
```

It simulates the scenario in ns.py, compares the files, and ends with:

```text
departures.csv, arrivals.csv, packets.csv equal Days byte for byte.
87 SimPy events, 10 packets, 5 delivered, 0 dropped.
```

With a Days binary, further scripts generate random networks and traffic from a
seed, run both simulators and compare them.
[Check it yourself](https://days.sh/docs/nspy/days/check) explains these checks and how to
record your own simulation, and the [reference fixtures](tests/reference/README.md)
hold the recorded runs.

## Speed compared with ns-3

ns.py is written in pure Python. On one processor core it takes about twice as
long as ns-3, which is written in C++, to simulate the same traffic:

| Fat tree | Traffic | ns-3 | ns.py | ns.py / ns-3 |
| --- | --- | ---: | ---: | ---: |
| 16 hosts | UDP | 0.64 s | 1.26 s | 2.0 |
| 128 hosts | UDP | 2.43 s | 5.17 s | 2.1 |
| 16 hosts | TCP Reno | 0.52 s | 0.95 s | 1.8 |
| 128 hosts | TCP Reno | 3.41 s | 5.84 s | 1.7 |

Both simulators use the same paths, and they send, deliver and drop the same
number of packets. All links run at 100 Gbit/s, and up to 200 packets wait at a
switch output.

* UDP: every host sends a packet of 1550 bytes every 205 ns, for 0.5 ms with 16
  hosts and 0.2 ms with 128 hosts. Each link has a delay of 5 µs.
* TCP: every host sends 1 MiB. Each link has a delay of 1 µs.

The times are medians of 10 to 12 runs, with the two simulators taking turns.
They do not include building the network. The computer was a virtual machine with
Intel Xeon processors (Sapphire Rapids). Its speed changed between the rows, so
compare the times within a row only. ns.py 0.6.0 ran on Python 3.15, and ns-3.46.1
as a release build without MPI and tracing.

ns-3 models more of each packet, such as its headers and the TCP handshake.
Delayed ACKs, SACK and TCP timestamps were off in ns-3. ns.py has neither delayed
ACKs nor timestamps, and the sender that was measured has no SACK, which is in a sender
of its own.

## Emulation mode

Similar to the emulation mode in the ns-3 simulator, `ns.py` supports an *emulation mode* that serves as a proxy between a real-world client (such as a modern web browser) and a real-world server (such as a node.js webserver). All incoming traffic from a real-world client is handled by the `ProxyPacketGenerator`, sent via a simulated network topology, and forwarded by the `ProxySink` to a real-world server. Here is a high-level overview of the design of `ns.py`'s emulation mode:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/TL-System/ns.py/main/docs/emulation/emulation_mode-dark.svg">
    <img src="https://raw.githubusercontent.com/TL-System/ns.py/main/docs/emulation/emulation_mode.svg" alt="A client and a server of the real world exchange messages with the ProxyPacketGenerator and the ProxySink. Between these two, ns.py forwards the packets through a simulated network with two switches, and the responses of the server take the way back."/>
  </picture>
</p>

`examples/real_traffic/proxy.py` has been provided as an example that shows how a real-world client and server can communicate using a simulated network environment as the proxy, and how `ProxyPacketGenerator` and `ProxySink` are to be used to achieve this objective.

The adapters use a plain SimPy environment with cooperative socket polling.
Call both proxies' `close()` methods in `finally` after a run; stopping the
environment alone does not close sockets. TCP receives are stream chunks, not
application messages, and simulated loss is not repaired by a proxy-internal TCP
model. See [Emulation mode](https://days.sh/docs/nspy/emulation) for the supported behavior.

### Testing the emulation mode with simple TCP and UDP echo servers

A simple echo client and echo server have been provided for an example demonstration how the proxy works. To run this example with the provided echo client and echo server, start the server first:

```shell
python examples/real_traffic/tcp_echo_server.py 10000
```

The TCP echo server will listen on port 10000 on `localhost`.

Now run the provided simple example for a TCP `ns.py` proxy:

```shell
python examples/real_traffic/proxy.py 5000 localhost 10000 tcp
```

This TCP proxy will now listen on port 5000, and redirects all traffic to `localhost:10000`, which is where the TCP echo server is.

Finally, run the TCP echo client:

```shell
python examples/real_traffic/tcp_echo_client.py localhost 5000
```

It will send one simple message to port 5000, where the TCP proxy is.

To use a UDP proxy instead, first run the UDP echo server, which listens on port 10000 on `localhost`:

```shell
python examples/real_traffic/udp_echo_server.py 10000
```

Then run the UDP `ns.py` proxy on port 5000, asking it to redirect all traffic to `localhost:10000`, where the UDP echo server is.

```shell
python examples/real_traffic/proxy.py 5000 localhost 10000 udp
```

Finally, run the UDP echo client:

```shell
python examples/real_traffic/udp_echo_client.py localhost 5000
```

### Testing the emulation mode with a simple HTTPS server

A simple HTTPS server has been provided in `examples/real_traffic`. To use it to test the emulation mode, you will need to generate a self-signed server certificate first:

```shell
openssl req -new -x509 -keyout server_cert.pem -out server_cert.pem -days 365 -nodes
```

Then run the HTTPS server:
```shell
python examples/real_traffic/https_server.py 4443 server_cert.pem
```

Now you can run the `ns.py` proxy with the HTTPS server as its destination:

```shell
python examples/real_traffic/proxy.py 5000 localhost 4443 tcp
```

Finally, run a `curl` HTTPS client to connect to the HTTPS server:

```shell
curl -v https://localhost:5000 --insecure
```

## Writing new network components

Start with the [SimPy tutorial](https://simpy.readthedocs.io/en/latest/simpy_intro/index.html).
A good way to write your own component that waits for packets, or that takes
time, is a SimPy process: a generator function that the constructor registers:

```python
self.action = env.process(self.run())
```

A process yields an event, such as `store.get()` or `env.timeout(delay)`, and
resumes when that event completes. Other processes can then run at the same
simulation time or advance the simulated clock. This concurrency uses simulated
time; ordinary simulations need not wait for wall-clock time to pass.

A FIFO serializer can express its timing directly:

```python
packet = yield self.store.get()
yield self.env.timeout(packet.size * 8.0 / self.rate)
self.out.put(packet)
```

Packet sizes are bytes and link rates are bits/second, so the factor of eight
converts bytes to bits. Times are in seconds. The speed of a `StackDelayer` is
in bytes/second, not bits/second.

Sources, shapers, delayers and monitors work this way. `Port`, `REDPort`,
`Wire`, `Host` and the schedulers are not processes: to save events, they
schedule their own events when packets arrive or leave.

Each repeating process path must yield an event. An idle server should wait for
work; repeatedly yielding zero-time events without eventual time progress can
still stall a simulation. The built-in schedulers choose the next packet after all arrivals
of the same instant and serve it without interruption.

Demultiplexers, splitters, sinks, and markers normally act synchronously inside
`put()` and need no process of their own. A downstream `put()` may call back
immediately, so register send/accounting state before forwarding. Connect an
output before running the environment, for example:

```python
generator.out = port
port.out = sink
env.run(until=100)
```

Numeric `env.run(until=100)` observes events before time 100; ordinary events
exactly at that boundary remain pending. Use a finite source and `env.run()` to
drain a network with no forever-running monitor. See
[`examples/composed_network.py`](examples/composed_network.py) for a finite
composition and [One buffer for several stages](https://days.sh/docs/nspy/building/shared-buffers) for stages with one limit.

Flow IDs identify routes and statistics. Schedulers use `flow_classes(packet)`
to map flows to scheduling classes without rewriting `packet.flow_id`. Lists
index configured integer class IDs; dictionaries support named or sparse class
IDs. Flows mapped to one class share its FIFO, priority, or finish-tag history,
according to the chosen discipline.

## Running Tests

Run the regression suite with:

```shell
uv run --locked pytest -q
```

The [test suite](tests) groups checks by component. For each pull request, on
Python 3.14 and 3.15, CI runs `ruff format --check`, `ruff check`, `ty check`,
the tests, the examples, `uv build`, and an import of every module from the
built wheel. To run the examples as CI does, with Matplotlib's headless `Agg`
backend and a 90-second timeout each:

```shell
uv run --locked python scripts/run_examples.py
```

It runs every example in [`examples/`](examples), several at the same time. If an
example's docstring shows its output, the script checks that the program still prints
it. The [real-traffic examples](examples/real_traffic) need the clients and servers
described above, and the [benchmarks](examples/benchmarks) take long, so run those
yourself.
