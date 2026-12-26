"""Compare seeded Go-back-N incasts and mixed cards with Days outside pytest."""

import argparse
import csv
from pathlib import Path
from random import Random
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory

from ns.utils.schedule import serialization_ns
from scripts.compare_days import compare
from scripts.days_reference import flow, network, traffic
from tests.exact.random_fabric import DISCIPLINES


def scenario(seed: int, mixed: bool, discipline: str) -> str:
    """Several hosts share a trunk. The far host also sends data back."""
    rng = Random(seed)
    leaves = rng.randint(2, 4)
    target = leaves + 1
    hosts = [*range(leaves), target]
    rng.shuffle(hosts)
    rate = rng.choice([8, 11, 16, 25]) * 10**9
    edges = [[i, leaves] for i in range(leaves)] + [[leaves, target]]
    rng.shuffle(edges)
    settings = []
    for a, b in edges:
        gbps = rng.choice([2, 3, 5] if b == target else [4, 8, 11, 25])
        delay = rng.choice([1, 50, rng.randint(1, 250)])
        settings.append(f"{{ rate_bps = {gbps * 10**9}, propagation_ns = {delay} }}")
    link = f"""[link]
propagation_ns = {rng.choice([0, 1, 64, 100])}
edge_attributes = [{", ".join(settings)}]
"""
    sizes = [rng.choice([64, 512, 1000, 1500, 2048]), rng.randint(100, 2500)]
    largest = max(*sizes, 128)
    # Every 30 seeds cover the five disciplines and six fabric combinations.
    mode = ("None", "Pfc", "Credit")[seed % 3]
    if mode == "Pfc":
        high = [rng.choice([128, 512, 1024, 2048]) for _ in range(3)]
        link += f"""mode = "Pfc"
[link.pfc]
host_links = {str(bool((seed // 6) % 2)).lower()}
xoff = {high + [0] * 5}
xon = {[rng.randrange(x) for x in high] + [0] * 5}
buffer_capacity = {[32000] * 3 + [0] * 5}
"""
    elif mode == "Credit":
        unit = rng.choice([64, 100, 256, 512])
        grant = (largest + unit - 1) // unit + rng.randrange(5)
        link += f"""mode = "Credit"
[link.credit]
unit_bytes = {unit}
initial_credits = {grant}
coalesce_units = {rng.randint(1, grant)}
"""

    switch = ""
    if discipline != "FIFO":
        key = "priorities" if discipline == "SP" else "weights"
        switch = f"{key} = {[rng.randint(1, 5) for _ in range(rng.randint(2, 4))]}\n"
    if seed % 2:
        limit = largest * rng.randint(1, 3) if mode == "None" else 256000
        low = rng.randint(1, largest)
        high = rng.choice([low, rng.randint(low, min(limit, 4096))])
        pmax = 1 if low == high else rng.choice([0.1, 0.5, 0.75, 1])
        switch += f"""ecn_capacity_bytes = {limit}
ecn = {{ kmin_bytes = {low}, kmax_bytes = {high}, pmax = {pmax} }}
"""
    topology = network(
        f"edges = {edges}\nhosts = {hosts}", seed=seed, port_rate=rate,
        link=link, switch=switch, discipline=discipline,
        capacity=rng.randint(1, 3) if mode == "None" else 0,
    )
    duration = rng.choice([0.00001, 0.0001, 0.0003, 0.001])
    topology = topology.replace("duration = 0.0001", f"duration = {duration}")

    def stream(src: int, dst: int, kind: str) -> str:
        mtu = rng.choice(sizes)
        size = mtu * rng.randint(4, 12) - rng.randrange(mtu)
        frame = serialization_ns(mtu, rate)
        start = rng.choice([0, 0, 1, frame])
        params = traffic(size, mtu, start, rng.choice([1, frame]))
        if kind == "RoCE":
            rto = rng.choice([0, 10_000, 30_000, 100_000])
            cadence = rng.randint(1, 3)
            window = rng.choice([0, 1, mtu, mtu + 1, 3 * mtu])
            if not rto and window:
                window = max(window, (cadence - 1) * mtu + 1)
            params += f"""[flow.traffic.roce]
congestion_control = "none"
retransmit_timeout_ns = {rto}
window_bytes = {window}
ack_every_packets = {cadence}
ack_size_bytes = {rng.choice([40, 64, 128])}
duplicate_ack = {str(bool(rto or rng.getrandbits(1))).lower()}
nack_interval_ns = {rng.choice([0, 1000, 500000])}
feedback_priority = {rng.randrange(3)}
"""
        elif kind == "TCP":
            cc = rng.choice(["TCPReno", "TCPCubic", "DCTCP"])
            params += f'[flow.traffic.tcp]\ncc_algorithm = "{cc}"'
        source = flow(kind, params, src, dst)
        return source.replace("graph =", f"priority = {rng.randrange(3)}\ngraph =")

    flows = [stream(i, target, "RoCE") for i in range(leaves)]
    flows += [stream(0, target, "RoCE"), stream(target, 0, "RoCE")]
    if mixed:
        for src, dst in [(0, target), (target, 0)]:
            flows += [stream(src, dst, "TCP"), stream(src, dst, "PacketDistribution")]
    rng.shuffle(flows)
    return topology + "".join(flows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=Path, required=True)
    parser.add_argument("--traffic", choices=["roce", "mixed"], required=True)
    parser.add_argument("--discipline", choices=DISCIPLINES)
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("--cases", type=int, default=200)
    args = parser.parse_args()
    if args.cases <= 0:
        parser.error("--cases must be positive")
    packets = delivered = drops = marked = nacks = 0
    with TemporaryDirectory() as tmp:
        source, output = Path(tmp) / "incast.toml", Path(tmp) / "ns"
        for seed in range(args.seed, args.seed + args.cases):
            kind = args.discipline or DISCIPLINES[seed % len(DISCIPLINES)]
            config = scenario(seed, args.traffic == "mixed", kind)
            source.write_text(config, encoding="utf-8")
            try:
                counts, diff = compare(source, output, args.days)
            except (CalledProcessError, ValueError) as error:
                raise SystemExit(f"seed={seed}\n{config}\n{error}") from error
            if diff is not None:
                raise SystemExit(f"seed={seed}\n{config}\n{diff}")
            packets += counts.packets
            delivered += counts.delivered
            drops += counts.dropped
            with (output / "packets.csv").open(encoding="utf-8") as file:
                for row in csv.DictReader(file):
                    marked += int(row["ecn_marked"])
                    nacks += row["kind"] == "roce_nack"
    print(
        f"{args.cases} {args.traffic} {args.discipline or 'all disciplines'} scenarios "
        f"equal byte for byte. {packets} packets, {delivered} delivered, "
        f"{drops} dropped, {marked} marked, {nacks} NACKs."
    )


if __name__ == "__main__":
    main()
