"""Compare fresh TCP incasts against Days, outside pytest.

uv run --locked python tests/exact/random_tcp.py --days /path/to/days --cases 200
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
from tests.exact.random_fifo import count_tied_drops


def scenario(seed: int) -> str:
    """Each leaf sends Reno and CUBIC to the center, which also sends data back."""
    rng = Random(seed)
    center = rng.randint(2, 5)
    hosts = list(range(center + 1))
    rng.shuffle(hosts)
    mss = rng.randint(100, 1500)
    rate = rng.choice([3, 7, 11, 13, 25]) * 1_000_000_000
    if 8 * mss * NS_PER_SECOND % rate == 0:
        mss += 1
    service = serialization_ns(mss, rate)

    # Different rates and propagation delays align the first segment from
    # each leaf at the same output. Fewer slots than leaves force a tied loss.
    rates = sorted(rng.sample([1, 2, 3, 5, 7, 11, 13, 25, 40], center))
    transit = serialization_ns(mss, rates[0] * 1_000_000_000) + rng.randint(1, 100)
    links = []
    for i, gbps in enumerate(rates):
        bps = gbps * 1_000_000_000
        delay = transit - serialization_ns(mss, bps)
        edge = [i, center] if rng.getrandbits(1) else [center, i]
        links.append((edge, f"{{ propagation_ns = {delay}, rate_bps = {bps} }}"))
    rng.shuffle(links)
    edges, attrs = zip(*links, strict=True)
    topology = network(
        f"edges = {list(edges)}\nhosts = {hosts}",
        capacity=rng.randrange(1, center),
        port_rate=rate,
        seed=seed,
        link=f"""[link]
propagation_ns = {rng.choice([0, 1, 10, 1000])}
edge_attributes = [{", ".join(attrs)}]""",
    )
    # Cover initial loss, the first timeout, and several backoffs.
    duration = rng.choice([0.0001, 1.1, 3.1, 7.1, 31.1, 90.0])
    topology = topology.replace("duration = 0.0001", f"duration = {duration}")
    start = rng.randrange(20)
    sources: list[str] = []

    def stream(src: int, dst: int, cc: str, packet: int, when: int) -> str:
        size = rng.randint(2 * packet, 15 * packet)
        params = traffic(size, packet, when, rng.randint(1, 1000))
        params += f'[flow.traffic.tcp]\ncc_algorithm = "{cc}"'
        return flow("TCP", params, src, dst)

    for i in range(center):
        for cc in ("TCPReno", "TCPCubic"):
            sources.append(stream(i, center, cc, mss, start))
        # Mix returning data and ACKs on the shared transmit queue.
        when = start + rng.choice([0, 1, service, transit + 2 * service])
        cc = "TCPReno" if i % 2 else "TCPCubic"
        sources.append(stream(center, i, cc, rng.randint(100, 1600), when))
    if rng.getrandbits(1):
        sources.append(rng.choice(sources))
    rng.shuffle(sources)
    return topology + "".join(sources)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("--cases", type=int, default=200)
    args = parser.parse_args()
    if args.cases <= 0:
        parser.error("--cases must be positive")
    events = packets = delivered = dropped = feedback = ties = after_timeout = 0
    start = perf_counter()
    with TemporaryDirectory() as tmp:
        source, output = Path(tmp) / "tcp.toml", Path(tmp) / "ns"
        for seed in range(args.seed, args.seed + args.cases):
            source.write_text(scenario(seed), encoding="utf-8")
            counts, difference = compare(source, output, args.days)
            if difference is not None:
                raise SystemExit(f"seed={seed}\n{source.read_text()}\n{difference}")
            split = count_tied_drops(output / "arrivals.csv")
            if not split:
                raise SystemExit(f"seed={seed} had no drop decided by a tie")
            with (output / "arrivals.csv").open(encoding="utf-8") as file:
                rows = list(csv.DictReader(file))
            feedback += sum(row["disposition"] == "feedback" for row in rows)
            if int(rows[-1]["time_ns"]) >= NS_PER_SECOND:
                after_timeout += 1
            events += counts.events
            packets += counts.packets
            delivered += counts.delivered
            dropped += counts.dropped
            ties += split
    elapsed = perf_counter() - start
    print(f"{args.cases} TCP scenarios equal byte for byte in {elapsed:.3f} s")
    print(
        f"{events} SimPy events, {packets} packets, {delivered} delivered, "
        f"{feedback} feedback, {dropped} dropped"
    )
    print(
        f"{ties} ties with admissions and drops, "
        f"{after_timeout} cases with traffic after 1 s"
    )


if __name__ == "__main__":
    main()
