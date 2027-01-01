# Changelog

## 0.7.0 (January 1, 2027)

Eight new protocols. ns.py now shares all
[41 protocols](docs/content/docs/protocols.mdx) of Days, with the same packet records
byte for byte.

### New

- [TCP with SACK](docs/content/docs/transport/sack.mdx): the receiver reports gaps, so
  that the sender repairs several losses in one round trip.
- [BBR version 3](docs/content/docs/transport/bbr.mdx): TCP paced by the measured
  delivery rate and round-trip time.
- [NSCC](docs/content/docs/transport/nscc.mdx) of Ultra Ethernet: congestion control for
  RoCE with selective recovery, from marks and queueing delay.
- [Falcon](docs/content/docs/transport/falcon.mdx): a transport for the network card that
  keeps packets out of order and sends again only what is missing.
- [Protective load balancing](docs/content/docs/transport/plb.mdx): a Swift or Falcon flow
  changes its path when congestion lasts.
- [Packet trimming](docs/content/docs/queues/trimming.mdx): a full switch forwards only
  the header, and the receiver asks for the rest again.
- [Adaptive routing](docs/content/docs/routing/adaptive.mdx): each switch sends a packet
  to a short queue, replies too. It needs `Network(..., adaptive=True)`.
- [Clear-to-send](docs/content/docs/collectives/clear-to-send.mdx) for collectives: a
  receiver holds back the next chunk until it has a free buffer.
- [ECN marks at departure](docs/content/docs/queues/ecn.mdx#mark-at-departure), besides
  marks on arrival.

### Results can differ

- Reno, CUBIC and DCTCP reduce their window after a loss from at most one congestion
  window. Old: from a window that duplicate ACKs had enlarged. A second timeout for the
  same segment leaves the slow start threshold alone.
- DRR gives a class its bytes when its turn starts. Old: when the round started again, so
  packets could leave in another order.
- A reply to a sprayed packet takes the way back of that transmission. Old: always the
  first path.
- RoCE with selective recovery doubles its timeout after each timeout that leads to a
  retry. A NACK that leads to a repair starts the wait again and does not count as a retry.
- HPCC adds 80 bytes by default, for every packet size. Old: one packet. Pass
  `ai_bytes=mtu` for the old increase.

### If you already used the new protocols from GitHub

- Adaptive routing needs `Network(..., adaptive=True)`. Without it `route_adaptive` raises
  a `ValueError`. A switch in such a network is one sender: its outputs share one
  `origin.number` and one count of events, and `origin.slot` is the port number. This can
  change which of two packets goes first in the same nanosecond, and which packets get an
  ECN mark.
- The ACKs of NSCC have the `kind` `roce_nscc_ack`. Old: `roce_selective_ack`.
- A TCP flow with BBR takes one more packet ID of its host when it starts.

## 0.6.1 (December 27, 2026)

Repairs emulation mode. Scripts for 0.6.0 run unchanged, except those that forgot a
`zero_buffer=True` (see below).

- Emulation mode keeps simulated links at their rate again. Old, since 0.5.0: each
  proxy read one chunk or datagram per 10 ms, so real traffic was held to that pace,
  and with both proxies busy the simulated clock could run ahead of the real one.
- In emulation mode, a real client or server may stop reading for as long as it likes.
  Old, since 0.5.0: after one second its connection was closed, and all other
  connections stood still during that second.
- In emulation mode, a real server that cannot be reached costs only the client that
  asked for it its connection, with a warning. Old: the whole simulation ended with an
  exception. A TCP server that listens on an IPv6 address only is found too.
- When simultaneous arrivals release TCP sends from two collectives on the
  same host, each opening window now takes its packet IDs together, as in
  Days. Previously the second sender could take an ID between two segments
  of the first window.
- A scheduler or shaper behind a stage with `zero_downstream_buffer=True` raises a
  `ValueError` if it lacks `zero_buffer=True`. Old: it never released a packet's
  place, so the shared buffer filled up and dropped everything after that.
- Every protocol has an example. The new ones are in `examples/` and
  `examples/collectives/`, and the [list of protocols](docs/content/docs/protocols.mdx) links them.

## 0.6.0 (December 27, 2026)

Changes since 0.5.0. The oldest supported Python is still 3.14 (not 3.14.1).

### What to change in your scripts

**Removed**

- BBR is gone: `ns.flow.bbr`, `ns.packet.bbr_generator`, `ns.packet.rate_sample`
  and `examples/bbr.py`. Use `TCPCubic`, `TCPReno` or `DCTCP`, or stay on 0.5.0.
- `Packet` no longer takes `last_ack_time`, `delivered` or `tx_in_flight`. If you
  passed `src`, `dst`, `flow_id` or `payload` by position, pass them by keyword.
  The fields `delivered_time`, `first_sent_time`, `lost`, `self_lost` and
  `is_app_limited` are gone too.
- TCP congestion controllers no longer have `pacing_rate`, `next_departure_time`,
  `rs` or `C`.

**Results can differ**

- Ports, wires, schedulers, timers and TCP count time in whole nanoseconds. Old:
  a transmission could end at `0.999987500156248`. New: it is rounded up to
  `0.999987501`. Shapers, delayers and `DistPacketGenerator` do not round.
- DRR and WFQ follow the rules of Days, so the order in which packets leave can
  differ. See [Schedulers](docs/content/docs/queues/schedulers.mdx).
- TCP Reno and CUBIC follow Days' rules too, so windows, retransmissions and
  completion times can differ. See [TCP](docs/content/docs/transport/tcp.mdx).
- If a packet leaves a full buffer in the same nanosecond as another arrives,
  the arrival is dropped. Old: the order of the two events decided.
- With random loss or delay on a `Wire`, the same seed can give another run:
  the wire now draws when a packet enters it. A new `delay_dist` or `loss_dist`
  applies to packets that enter later.
- `PortMonitor` and `ServerMonitor` sample after the deliveries of the same
  instant.
- A new `port.rate` on a `Port` applies to packets that arrive after the change.
  Old: also to those already waiting. For a rate that changes during a run, use
  a `FIFOServer`, which reads the rate when each transmission starts. It limits
  waiting packets with `waiting_limit` and has no `qlimit`.
- A `Port` reads `out` when it admits a packet, so set `out` before the first
  packet arrives. Rewiring applies to packets that arrive later. Old: when the
  packet left.
- A scheduler reads `out` when it chooses a packet to send. Old: when the packet
  had been sent. A `Host`, which is new, does the same.
- `port.store` and `wire.store` are snapshots. Read `port.store.items` anew each
  time. Old: a store that you could keep in a variable.
- `len(port.store.items)` now includes the packet being sent. Old: only the
  packets waiting behind it. The queue length that a port prints with
  `debug=True` changed in the same way.
- `stores` on a scheduler no longer holds the waiting packets, so counting its
  items gives another number. Use `size(class_id)`.

**Code that reads or extends components**

- `put()` returns `None` if the packet is dropped, and something else if it is
  accepted. Old: switches, demultiplexers, splitters, delayers, sinks and
  `TrTCM` returned `None` for every packet, and a `Wire` never did. A TCP sender
  still returns `None` for every ACK.
- Ports, wires and schedulers are no longer SimPy processes: `action` and `run`
  are gone, and so is `update_stats` on schedulers. A subclass that overrode them
  must be rewritten.
- Some internal state is gone, such as `downstream_store` on ports, `store` on
  `WFQServer` and `VirtualClockServer`, `vtime` and `finish_times` on
  `WFQServer`, `active_queue` and `head_of_line` on `DRRServer`, and
  `priorities_list` on `SPServer`. Use `size()`, `byte_size()`,
  `total_packets()` and the packet counters.
- On a `FairPacketSwitch`, `egress_ports[i]` still has the counters of an output,
  but no `store` or `rate`. Set the rate on `ports[i]`.
- `SPServer` and `VirtualClockServer` now raise `ValueError` for a rate that is
  not positive and finite, as `DRRServer` and `WFQServer` did.
- In your own stage behind `zero_downstream_buffer=True`,
  `upstream_store.get()` returns the packet. Old: an event,
  `packet = yield upstream_store.get()`. New: `packet = upstream_store.get()`.
  `remove_packet(upstream_store, packet)` works in both versions.
- `wire.store.items` lists the packets on the wire. Old: `(packet, entry time)`
  pairs, for the packets waiting behind the one on its way.
- `byte_size` of a port can be a float, such as `600.0`.
- On `TCPPacketGenerator`, `action` is an event, not a process, so it has no
  `is_alive`. `run` and `cwnd_available` are gone. `smoothed_rtt`, `rtt_var` and
  `last_arrival` are read-only.
- A subclass of `TCPCubic` that overrides `dupack_over` or `cubic_update` must
  accept one more optional argument (the current time, or the acknowledged
  bytes).
- The text printed with `debug=True` changed, mostly for schedulers.

### New

- [`Network`](ns/topos/network.py): hosts, switches and links from a NetworkX graph.
- [`Host`](ns/host/host.py) and `ConstantSource`.
- A [`Wire`](docs/content/docs/building/links.mdx) takes a plain number of seconds as its
  delay, as well as a function.
- `FIFOServer`, and a `waiting_limit` on the packets waiting in a port or
  scheduler.
- Examples [`parallel_sweep.py`](examples/parallel_sweep.py),
  [`roce.py`](examples/roce.py) and [`allreduce.py`](examples/allreduce.py).
- [DCTCP](docs/content/docs/transport/tcp.mdx).
- RoCE with [Go-back-N](docs/content/docs/transport/roce.mdx) or
  [selective recovery](docs/content/docs/transport/selective-recovery.mdx).
- [DCQCN](docs/content/docs/transport/dcqcn.mdx), [HPCC](docs/content/docs/transport/hpcc.mdx) and
  [Swift](docs/content/docs/transport/swift.mdx).
- [WRR](docs/content/docs/queues/schedulers.mdx) scheduling.
- [ECN marking](docs/content/docs/queues/ecn.mdx), [PFC](docs/content/docs/queues/pfc.mdx)
  and [link credits](docs/content/docs/queues/credits.mdx).
- [Collectives](docs/content/docs/collectives/index.mdx) and
  [NVLink](docs/content/docs/collectives/nvlink.mdx).
- [Leaf-spine, rail, torus and Dragonfly](docs/content/docs/routing/topologies.mdx) topologies.
- [ECMP](docs/content/docs/routing/rail-ecmp.mdx) and
  [per-packet spraying](docs/content/docs/routing/spraying.mdx) in several
  modes.
- [`Recorder`](docs/content/docs/building/monitors.mdx#record-a-link-without-days) and
  [byte-for-byte comparison with Days](docs/content/docs/days/index.mdx).

### Faster

Most components now need fewer SimPy events for each packet. A `Port`, `Host`
or scheduler that sends straight into its own `Wire` (`origin=port.origin`),
with a number as delay, [books the arrival](docs/content/docs/building/links.mdx#booking-ahead)
at the far end ahead. That saves one more event per packet on each link. The
links of a `Network` with a delay are set up this way.

On a k=4 fat tree, one processor core simulates the same traffic 2.0 times as
fast as version 0.5.0 with UDP, 2.1 times with TCP CUBIC and 3.5 times with DRR.
