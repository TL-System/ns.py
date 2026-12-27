"""Compare seeded switch fabrics against fresh Days scalar runs outside pytest."""

import argparse
import csv
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from ns.utils.schedule import serialization_ns
from scripts.compare_days import compare
from scripts.days_reference import flow, network, traffic

DISCIPLINES = ("FIFO", "SP", "DRR", "WRR", "WFQ")
MECHANISMS = ("ecn", "pfc", "credit")


def scenario(seed: int, mechanism: str, discipline: str) -> str:
    """Incast over a shared trunk, then fan out to two host-facing links."""
    rng = Random(seed)
    leaves = rng.randint(2, 5)
    fork = leaves + rng.randint(1, 2)
    hosts = [*range(leaves), fork + 1, fork + 2]
    rng.shuffle(hosts)
    rate = rng.choice([8, 11, 16, 25, 40]) * 10**9
    cables = []
    for i in range(leaves):
        cables.append((i, leaves, rng.choice([7, 8, 13, 20, 25])))
    for i in range(leaves, fork):
        cables.append((i, i + 1, rng.choice([3, 4, 7, 10])))
    cables.extend([(fork, fork + 1, rng.choice([1, 2, 4])), (fork, fork + 2, 3)])
    rng.shuffle(cables)
    edges = [[a, b] if rng.getrandbits(1) else [b, a] for a, b, _ in cables]
    settings = ", ".join(
        f"{{ propagation_ns = {rng.randint(1, 200)}, rate_bps = {gbps * 10**9} }}"
        for _, _, gbps in cables
    )
    link = f"""[link]
propagation_ns = {rng.choice([0, 1, 64, 250])}
edge_attributes = [{settings}]
"""
    classes = rng.randint(2, leaves)
    switch = ""
    if discipline == "SP":
        switch += f"priorities = {[rng.randrange(4) for _ in range(classes)]}\n"
    elif discipline != "FIFO":
        switch += f"weights = {[rng.randint(1, 5) for _ in range(classes)]}\n"

    sizes = [
        rng.choice([64, 512, 1000, 1500, 2048, rng.randint(100, 2400)])
        for _ in range(leaves)
    ]
    if mechanism == "ecn" or rng.randrange(3) == 0:
        low = rng.randint(1, max(sizes))
        high = rng.choice([low, low + max(sizes), low + rng.randint(10, 5000)])
        pmax = 1 if high == low else rng.choice([0.01, 0.2, 0.375, 0.9, 1])
        capacity = high + rng.randint(0, 9000) if mechanism == "ecn" else 256000
        switch += f"ecn_capacity_bytes = {capacity}\n"
        ramp = f"kmin_bytes = {low}, kmax_bytes = {high}, pmax = {pmax}"
        if rng.randrange(4) == 0:
            rates = {rate, *(gbps * 10**9 for _, _, gbps in cables)}
            step = f"kmin_bytes = {low}, kmax_bytes = {low}, pmax = 1"
            rows = [
                f"{{ rate_bps = {r}, {ramp if r >= rate else step} }}"
                for r in sorted(rates)
            ]
            switch += f"ecn_by_rate = [{', '.join(rows)}]\n"
        else:
            switch += f"ecn = {{ {ramp} }}\n"
    if mechanism == "pfc":
        # 32 kB leaves headroom for the largest frame and round-trip delay.
        xoff = [rng.choice([512, 1000, 2048, 3500]) for _ in range(2)]
        xon = [rng.randrange(k) for k in xoff]
        # Disable priority 2 by either a zero XOFF or zero pause quanta.
        third = rng.choice([0, 1024])
        link += f"""mode = "Pfc"
[link.pfc]
host_links = {str(bool(seed % 2)).lower()}
xoff = {xoff + [third] + [0] * 5}
xon = {xon + [0] * 6}
buffer_capacity = {[32000] * 3 + [0] * 5}
"""
        if third:
            link += "pause_quanta = [1, 1, 0, 0, 0, 0, 0, 0]\n"
    if mechanism == "credit":
        unit = rng.choice([64, 100, 256, 512, 1000])
        initial = (max(sizes) + unit - 1) // unit + rng.randrange(6)
        link += f"""mode = "Credit"
[link.credit]
initial_credits = {initial}
unit_bytes = {unit}
coalesce_units = {rng.randint(1, initial)}
"""

    topology = network(
        f"edges = {edges}\nhosts = {hosts}",
        switch=switch,
        link=link,
        discipline=discipline,
        port_rate=rate,
        seed=seed,
        capacity=rng.randint(1, 5) if mechanism == "ecn" else 0,
    ).replace("duration = 0.0001", "duration = 0.01")

    def stream(src: int, dst: int, size: int, priority: int) -> str:
        gap = rng.choice([1, 50, serialization_ns(size, rate)])
        total = size * rng.randint(6, 16) - rng.randrange(size)
        params = traffic(total, size, rng.choice([0, 10, 50]), gap)
        source = flow("PacketDistribution", params, src, dst)
        return source.replace("graph =", f"priority = {priority}\ngraph =")

    sources = []
    for i, size in enumerate(sizes):
        priority = i % 2 if i < 2 else rng.randrange(3)
        sources.append(stream(i, fork + 1, size, priority))
        # The two flows from a host may share a PFC priority. A pause then
        # blocks both destinations. Priority 2 is always uncontrolled.
        sources.append(stream(i, fork + 2, rng.choice(sizes), rng.randrange(3)))
    if rng.getrandbits(1):
        sources.append(stream(fork + 2, 0, rng.choice(sizes), 1))
    rng.shuffle(sources)
    return topology + "".join(sources)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=Path, required=True)
    parser.add_argument("--mechanism", choices=MECHANISMS, required=True)
    parser.add_argument("--discipline", choices=DISCIPLINES)
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("--cases", type=int, default=200)
    args = parser.parse_args()
    if args.cases <= 0:
        parser.error("--cases must be positive")
    packets = delivered = dropped = events = marked = 0
    with TemporaryDirectory() as tmp:
        source, output = Path(tmp) / "fabric.toml", Path(tmp) / "ns"
        for i in range(args.cases):
            kind = args.discipline or DISCIPLINES[i % len(DISCIPLINES)]
            seed = args.seed + i
            source.write_text(scenario(seed, args.mechanism, kind), encoding="utf-8")
            counts, diff = compare(source, output, args.days)
            if diff is not None:
                raise SystemExit(f"seed={seed}\n{source.read_text()}\n{diff}")
            if counts.delivered + counts.dropped != counts.packets:
                raise SystemExit(f"seed={seed} did not drain\n{source.read_text()}")
            with (output / "packets.csv").open(encoding="utf-8") as file:
                marked += sum(int(row["ecn_marked"]) for row in csv.DictReader(file))
            packets += counts.packets
            delivered += counts.delivered
            dropped += counts.dropped
            events += counts.events
    print(
        f"{args.cases} {args.mechanism} {args.discipline or 'mixed'} scenarios "
        f"equal byte for byte. {packets} packets, {delivered} delivered, "
        f"{dropped} dropped, {marked} marked, {events} events."
    )


if __name__ == "__main__":
    main()
