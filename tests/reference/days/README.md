# Days scalar references

Each `<name>.json` contains the parsed Days scenario, IDs and observations from
one small run. The adjacent `<name>/` holds the exact bytes of `departures.csv`,
`arrivals.csv` and `packets.csv`, including the headers for runs with no wire
traffic. Compare these files byte for byte, preserving row order at ties.
`csv_sha256` records their digests. The Python test needs neither Rust nor a
Days checkout.

`nvlink_times.csv` lists, for each transfer of the NVLink, NVLS and hierarchical
cases, when it starts, when the send completes and when the last byte arrives, in
nanoseconds, as Days reports them in `collective.csv`. The
[extraction script](../../collectives/nvlink_reference.py) rewrites it.

## Fresh comparisons

For new scenarios use Days `8224be43c8d6d1683076e48c413c4c2e0b31f2cd`.
With `DAYS_ROOT` pointing to a clean checkout of that revision, run

```sh
export CARGO_TARGET_DIR="$HOME/.cache/ns.py/days-target"
cargo +1.101.0 build --release --locked --manifest-path "$DAYS_ROOT/Cargo.toml"
export DAYS="$CARGO_TARGET_DIR/release/days"
uv run --locked python scripts/compare_days.py tests/reference/scenarios/selective_backoff.toml --days "$DAYS"
```

See [the comparison instructions](../../../docs/content/docs/days/check.mdx#run-days-yourself)
for the random checks. All 33 scenarios that this revision accepts still give the
recorded CSVs. It runs DCQCN on RoCE queue pairs only. The standalone `dcqcn`
case uses a token bucket and keeps its recording from `fa99eb32`.

## Regeneration

To regenerate all 34 recordings, the script requires a clean Days checkout at
`6e1be6e6907e2f423ddbeb74ae10298621812108`. This revision changed the DRR
order of service and still supports the standalone source. The other 33
runs retain their original `days_commit` of `fa99eb32e57762c635f57904a269093d93f4fcbf`.
Regenerating all files also updates those revision fields. With `DAYS_ROOT`
pointing to that checkout, run

```sh
export CARGO_TARGET_DIR="$HOME/.cache/ns.py/days-target"
cargo build --locked --manifest-path "$DAYS_ROOT/Cargo.toml" --release --bin days -j 8
uv run --locked python scripts/days_reference.py
```

Use `--days /path/to/days` to select another executable or `--output DIR` to
review the results separately. The script checks the build revision recorded
in `summary.json`. It runs `--engine scalar --observe full` in temporary
directories and keeps no wall times, paths or timestamps from the build host.
Run `uv run --locked pytest -q tests/reference/days` to check the files.

## Logical processes and directed links

Index `logical_processes` and `links` by their numeric IDs. Each host has one
logical process (LP). A switch has one LP per egress port, each with queue 0.
For example, in `fifo.json` LP 3 owns switch 0's port toward switch 1 and
transmits on link 3. Local NVLink notifications use directed host-to-host
links owned by the sending host. These can shift link IDs without adding LPs.

A link's `source_lp` owns the transmission. Its `target_lp` is the destination
host or the reverse port on the receiving switch, as in Days' link descriptor.
For a specific packet, the CSV `target` and arrival `node` on a switch identify
the port for the **next** link on the packet's route. For instance link 3 in
the FIFO case has `target_lp = 5`, while that packet arrives at LP 4 for
service on link 4.

## Reading a fixture

- `scenario` is the actual input, with Days' field names. Times are in seconds
  unless marked `_ns`. `port_rate` and `*_bps` are bits per second, `*_gbps` are
  gigabits per second. Sizes are bytes. TailDrop `capacity` counts waiting
  packets. ECN uses the byte limit instead. Each custom host attaches to the
  switch with its ID. In the two-switch line the middle link is the bottleneck.
- `observed` uses integer nanoseconds on the simulation clock. For each packet,
  `route` lists directed link IDs. `departures_ns[i]` is the end of serialization
  on link `i` of that route. `arrivals_ns[i]` includes propagation. Drops stop
  both lists early. Packets are in first-departure order. `payload` identifies
  one transmission attempt. TCP sequences and RoCE PSNs are byte offsets.
  `last_ack_ns` is indexed by flow. Subtract the flow start time in nanoseconds
  to get elapsed time.
- `service` lists bottleneck departures in order. DRR deficits are bytes, WRR
  allowances count packets, and WFQ tags are exact fractions in bits.
  `aqm` records admission and marking per port. `pfc` distinguishes threshold
  crossings from received controls. `credit_returns` records the reverse
  control deliveries scheduled at service start.
- `tcp` and `dcqcn` give controller transitions. CUBIC scaled windows are in
  billionths of an MSS. DCTCP alpha has scale 65,536. Divide fields ending in
  `_q16`, `_q32` or `_q63` by the corresponding power of two. For HPCC and Swift,
  `feedback` samples the exported sender state after each ACK at time `t` by
  replaying to exclusive horizon `t + 1`. HPCC hop stamps come from the same
  ACK just before delivery. Credit returns also use short replays. These fields
  and packet headers use the pinned CLI's `state.txt` where CSV lacks them.
- ECMP `flow_paths` and sprayed packets' `switches` use physical switch IDs in
  traversal order. End hosts are in the flow graph. In the four-port fat tree,
  switches 0–7 are edges, 8–15 aggregations and 16–19 cores. The spray
  `path_index` is Days' choice for that send. The two common spraying modes are
  `random` and `permute`. Only ns.py offers round-robin. In the rail case,
  0–1 are leaves and 2–3 are spines. Add six for ns.py's rail switch IDs.
- Collective `stages` record each message when its last prerequisite is met.
  A 1 ns start marker makes roots visible. `completion_ns` gives the instant
  the end marker starts at each rank, before that marker adds its own 1 ns.
  `duration_ns` is the local notification delay and is zero for TCP stages.
  NVLS also records the head's reduction timer. Local notifications contribute
  no wire bytes. Seeded all-to-all `messages` lists only nonempty remote sends.
