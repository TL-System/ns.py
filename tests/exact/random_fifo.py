"""Run fresh scalar comparisons by hand, outside pytest.

uv run --locked python tests/exact/random_fifo.py --days /path/to/days
uv run --locked python tests/exact/random_fifo.py --days /path/to/days --discipline DRR
"""

import argparse
import csv
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import perf_counter

from ns.utils.schedule import NS_PER_SECOND, serialization_ns
from scripts.compare_days import compare
from scripts.days_reference import flow, network, traffic


def scenario(seed: int, discipline: str = "FIFO") -> str:
    """Several leaves feed a common port, then zero to two more switches."""
    rng = Random(seed)
    leaves = rng.randint(3, 6)
    target = leaves + rng.randrange(3)
    hosts = [*range(leaves), target]
    rng.shuffle(hosts)
    capacity = rng.randrange(1, leaves)

    # Require a fractional transmission time for the first burst. Packet sizes
    # are in bytes and link rates in bits per second.
    rate = rng.choice([3, 7, 11, 13, 25]) * 1_000_000_000
    # Keep the original FIFO seeds. Include multi-round DRR heads as well
    # as packets shorter than a quantum in the scheduled runs.
    packet = rng.randint(50, 950 if discipline == "FIFO" else 4500)
    if 8 * packet * NS_PER_SECOND % rate == 0:
        packet += 1
    service = serialization_ns(packet, rate)

    # The slowest sender has the lowest process number. Compensate with
    # propagation so it departs last but gets the first slot at the shared port.
    rates = sorted(rng.sample([2, 3, 5, 7, 11, 17, 25, 40], leaves))
    transit = serialization_ns(packet, rates[0] * 1_000_000_000) + rng.randint(1, 20)
    cables = []
    for i, gbps in enumerate(rates):
        bps = gbps * 1_000_000_000
        delay = transit - serialization_ns(packet, bps)
        cables.append(([i, leaves], bps, delay))
    for i in range(leaves, target):
        bps = rng.randint(2, 20) * 1_000_000_000
        cables.append(([i, i + 1], bps, rng.randint(1, 50)))
    rng.shuffle(cables)
    edges = [pair if rng.getrandbits(1) else pair[::-1] for pair, _, _ in cables]
    attributes = ", ".join(
        f"{{ propagation_ns = {delay}, rate_bps = {bps} }}" for _, bps, delay in cables
    )
    # More flows than classes exercise the modulo mapping at every switch.
    classes = ""
    if discipline != "FIFO":
        count = rng.randint(2, leaves)
        if discipline == "SP":
            classes = f"priorities = {[rng.randrange(4) for _ in range(count)]}"
        else:
            classes = f"weights = {[rng.randint(1, 9) for _ in range(count)]}"
    topology = network(
        f"edges = {edges}\nhosts = {hosts}",
        capacity=capacity,
        port_rate=rate,
        discipline=discipline,
        switch=classes,
        seed=seed,
        link=f"""[link]
propagation_ns = {rng.choice([0, 1, 5, 100])}
edge_attributes = [{attributes}]""",
    )

    start = rng.randrange(10)
    gap = rng.choice([1, service, service + 1, 2 * service])
    sources = []
    for i in range(leaves):
        size = rng.randint(4, 10) * packet - rng.randrange(packet)
        params = traffic(size, packet, start, gap)
        sources.append(flow("PacketDistribution", params, i, target))
    # A second flow shares a host counter. Some have identical flow keys.
    if rng.getrandbits(1):
        sources.append(rng.choice(sources))
    else:
        params = traffic(rng.randint(200, 3000), rng.randint(100, 900), start + 1, gap)
        other = rng.randrange(leaves)
        sources.append(flow("PacketDistribution", params, other, target))
    rng.shuffle(sources)
    return topology + "".join(sources)


def count_tied_drops(path: Path) -> int:
    """Count port instants where some simultaneous arrivals got in and others lost."""
    outcomes: dict[tuple[str, str], set[str]] = {}
    with path.open(encoding="utf-8") as file:
        for row in csv.DictReader(file):
            key = row["node"], row["time_ns"]
            outcomes.setdefault(key, set()).add(row["disposition"])
    return sum(actions == {"admitted", "dropped"} for actions in outcomes.values())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=Path, required=True)
    parser.add_argument(
        "--discipline",
        choices=["FIFO", "SP", "DRR", "WRR", "WFQ"],
        default="FIFO",
    )
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("--cases", type=int, default=200)
    args = parser.parse_args()
    if args.cases <= 0:
        parser.error("--cases must be positive")
    packets = events = delivered = dropped = ties = 0
    start = perf_counter()
    with TemporaryDirectory() as tmp:
        source, output = Path(tmp) / "incast.toml", Path(tmp) / "ns"
        for seed in range(args.seed, args.seed + args.cases):
            source.write_text(scenario(seed, args.discipline), encoding="utf-8")
            counts, difference = compare(source, output, args.days)
            if difference is not None:
                raise SystemExit(f"seed={seed}\n{source.read_text()}\n{difference}")
            split = count_tied_drops(output / "arrivals.csv")
            if split == 0:
                raise SystemExit(f"seed={seed} had no drop decided by a tie")
            ties += split
            packets += counts.packets
            delivered += counts.delivered
            dropped += counts.dropped
            events += counts.events
    elapsed = perf_counter() - start
    print(
        f"{args.cases} {args.discipline} scenarios equal byte for byte "
        f"in {elapsed:.3f} s"
    )
    print(f"{packets} sourced, {delivered} delivered, {dropped} dropped")
    print(f"{ties} ties with both admissions and drops at the same port")
    print(
        f"{events} SimPy events, {events / packets:.3f} per sourced packet, "
        f"{events / delivered:.3f} per delivered packet"
    )


if __name__ == "__main__":
    main()
