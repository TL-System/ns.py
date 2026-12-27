# Changelog

## Unreleased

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

- Times inside `ns` are whole nanoseconds. Old: a transmission could end at
  `0.999987500156248`. New: it is rounded up to `0.999987501`.
- DRR and WFQ follow the rules of Days, so the order in which packets leave can
  differ. See [scheduling choices](docs/model_notes.md#scheduling-choices).
- TCP Reno and CUBIC follow Days' rules too, so windows, retransmissions and
  completion times can differ. See [congestion control](docs/model_notes.md#congestion-control-and-transport).
- A packet that leaves a buffer in the same nanosecond as another arrives still
  takes up its place. Old: the order of the two events decided.
- With random loss or delay on a `Wire`, the same seed can give another run:
  the wire now draws when a packet enters it.
- `PortMonitor` and `ServerMonitor` sample after the deliveries of the same
  instant.

**Code that reads or extends components**

- `put()` returns `None` when a packet is dropped and something else when it is
  accepted. Old: switches, demultiplexers, splitters, delayers and `TrTCM`
  always returned `None`, so do not read `None` from them as anything but a drop.
- Ports, wires and schedulers are no longer SimPy processes: `action` and `run`
  are gone, and so is `update_stats` on schedulers. A subclass that overrode them
  must be rewritten.
- Some internal state is gone, such as `downstream_store` on ports, `store`,
  `vtime` and `finish_times` on `WFQServer`, and `priorities_list` on `SPServer`.
  Use `size()`, `byte_size()`, `total_packets()` and the packet counters.
- On a `FairPacketSwitch`, `egress_ports[i]` still has the counters of an output,
  but no `store` or `rate`. Set the rate on `ports[i]`.
- A scheduler rate that is not positive and finite raises `ValueError`.
- `RetainedStore.get()` returns the packet, not an event. `byte_size` can be a
  float.
- On `TCPPacketGenerator`, `action` is an event, not a process, so it has no
  `is_alive`. `run` and `cwnd_available` are gone. `smoothed_rtt`, `rtt_var` and
  `last_arrival` are read-only. In `SegmentState`, `first_tx_time` and
  `last_tx_time` are now `first_tx_ns` and `last_tx_ns`, in nanoseconds.
- A subclass of `TCPCubic` that overrides `dupack_over` must accept the current
  time as an optional argument.
- The text printed with `debug=True` changed, mostly for schedulers.

### New

- [`Network`](ns/topos/network.py): hosts, switches and links from a NetworkX graph.
- [`Host`](docs/exact.md#tcp-flows) and `ConstantSource`.
- [DCTCP](docs/model_notes.md#congestion-control-and-transport).
- RoCE with [Go-back-N](docs/model_notes.md#roce-go-back-n) or
  [selective recovery](docs/model_notes.md#roce-selective-recovery).
- [DCQCN](docs/model_notes.md#dcqcn), [HPCC](docs/model_notes.md#hpcc) and
  [Swift](docs/model_notes.md#swift).
- [WRR](docs/model_notes.md#scheduling-choices) scheduling.
- [ECN marking](docs/model_notes.md#ecn), [PFC](docs/model_notes.md#priority-flow-control)
  and [link credits](docs/model_notes.md#link-credits).
- [Collectives](docs/model_notes.md#collective-transfers) and
  [NVLink](docs/model_notes.md#nvlink-on-a-rail-fabric).
- [Leaf-spine, rail, torus and Dragonfly](docs/protocols.md) topologies.
- [ECMP](docs/model_notes.md#rail-ecmp) and
  [per-packet spraying](docs/model_notes.md#per-packet-spraying).
- [`Recorder`](docs/exact.md#record-a-link-without-days) and
  [byte-for-byte comparison with Days](docs/exact.md).

### Faster

Most components now need fewer SimPy events for each packet: a FIFO port
computes its departures when packets arrive, and a scheduler needs two events
for a packet instead of running a process. In a `Network`, a link with a fixed
delay behind a host or a FIFO switch output needs one event per packet for
sending and propagation together.
