# Days CPU reference fixtures

Ordinary Python tests read `days_fifo.json`; Rust and a Days checkout are only
needed to regenerate it. This is one hand-built FIFO case, not a simulator
adapter framework. `days_fifo.rs` calls the public `run_cpu_with_observations`
API with `ObservationMode::Full` and two workers, and emits its actual departure
and arrival records. A full Scalar-result comparison is a secondary assertion.

Replay with the clean, pinned Days revision:

```sh
uv run --locked python tests/reference/regenerate_days_fifo.py \
  --days-root /path/to/days
uv run --locked pytest -q tests/port/test_days_fifo.py
```

The wrapper checks the revision and tracked-file cleanliness, creates a temporary
Cargo project with a path dependency on `days-executor`, copies the retained
helper lockfile, and runs Cargo with `--locked`. It removes its build directory
when finished and leaves both Days source and build output untouched. Use
`--output /tmp/days_fifo.json` to review regenerated observations before replacing
the recorded fixture.

Packets arrive directly at switch node 1, in the listed order; route link 0 is
metadata for the already completed source hop. Link 1 serializes at 8 Gbit/s and
propagates for 100 ns to terminal host 2. Queue capacity 0 in Days and `qlimit=None`
in ns.py both permit this unbounded case. Finite capacities are not compared here.
Days counts waiting packets, like `waiting_limit` in ns.py, while `qlimit` counts
the packet in service too.
The packets cover simultaneous arrivals, arrival during service, arrival at a
service completion, and restart after an idle period. Sizes make every
serialization interval an integral number of nanoseconds.

Days includes its 5225 ns stop time, which is the last delivery. The Python test
drains all events for this finite case so it includes that delivery; the test
also asserts the drain ends at the same cutoff. Selection identity is exact.
The 0.000001 ns timing tolerance covers floating-point accumulation only and
rejects even a one-nanosecond difference. Global admission/delivery trace order
is not compared across unrelated links.

The [FIFO fixture](days_fifo.json) records the reference revision, replay
command, compiler version, helper source and dependency-lock hashes, explicit
input, and actual CPU output. The [FIFO tests](../port/test_days_fifo.py)
check the results against hand calculations and the simulated port and wire.

## Days CPU scheduler fixtures

The same wrapper regenerates the recorded SP, DRR, and WFQ cases with
`--case schedulers`. Run `uv run --locked pytest -q tests/scheduler/test_days_schedulers.py` to consume them without Rust.
The [scheduler fixture](days_schedulers.json) records the inputs and CPU
departures. The [comparison tests](../scheduler/test_days_schedulers.py)
check four matching cases and one WFQ counterexample. In the counterexample,
this older CPU revision drops a class's weight as soon as its last packet has
left. Later Days and ns.py keep counting it while its fluid work lasts, so
they send packet 12 before packet 9.

## Days CPU TCP fixtures

The TCP cases use Days `fa99eb32e57762c635f57904a269093d93f4fcbf`.
[`days_tcp.rs`](days_tcp.rs) sets the initial controller state directly so
each case retains its own initial window and threshold. It runs the public
CPU observation API with two workers and full observations, then checks the
whole result and the TCP transition CSV against the scalar engine. The
wrapper checks the TCP revision and builds in a temporary directory with the
retained lockfile.

```sh
uv run --locked python tests/reference/regenerate_days_fifo.py \
  --case tcp --days-root /path/to/days
uv run --locked pytest -q tests/flow/test_days_tcp_reference.py
```

The four direct cases send 6,267 bytes with a 512-byte MSS, a 123-byte tail,
40-byte immediate ACKs, 8 Gbit/s links and 100 ns propagation per direction.
Reno starts with 1,024 bytes and CUBIC with 512. Two cases set a 2,048-byte
threshold to exercise avoidance. Two loss cases start at 4,096 bytes and
feed a 64 Gbit/s source into an 8 Gbit/s bottleneck with four waiting slots.
The shorter Reno timeout case starts at 1,024 bytes with one waiting slot.

The [comparison tests](../flow/test_days_tcp_reference.py) replay the
[recorded feedback](days_tcp.json) through a sender and compare the state
before and after each transition. All times are integer nanoseconds and
CUBIC windows use one billion units per segment. The tests also simulate
all seven paths and compare data sequences, sizes, cumulative ACKs,
departures and deliveries exactly. A change of one nanosecond or one
scaled CUBIC unit fails the comparison.
