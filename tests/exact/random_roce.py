"""Compare seeded RoCE incasts with Days outside pytest."""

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


def controller(rng: Random, rate: int, frame: int, unreliable: bool) -> str:
    """Vary the initial rate, recovery and ties between controller timers."""
    maximum = rate // 10**9 * rng.choice([0.5, 1, 1, 2])
    decrease = rng.choice([99, 999, 4000, max(1, frame - 1)])
    settings = f"""[flow.traffic.dcqcn]
max_rate_gbps = {maximum}
rate_gbps = {maximum / rng.choice([1, 1, 2, 4])}
min_rate_gbps = {rng.choice([0.1, 0.25, 1])}
g = {rng.choice(["0", "0.00390625", "0.1234567890123456789", "0.5", "1"])}
alpha_resume_interval_ns = {rng.choice([1000, frame, decrease + 1])}
rate_decrease_interval_ns = {decrease}
rp_timer_ns = {rng.choice([2000, 50000, 2 * decrease, 900000])}
ai_rate_gbps = {rng.choice([0, 0.05, 0.5])}
hai_rate_gbps = {rng.choice([0.1, 1])}
fast_recovery_times = {rng.randrange(4)}
clamp_target_rate = {str(bool(rng.getrandbits(1))).lower()}
"""
    if unreliable:
        pacing = rng.choice([1000, frame, max(1, frame // 2)])
        settings += f"""pacing_interval_ns = {pacing}
cnp_interval_ns = {rng.choice([0, 100, frame, 2 * frame, 8000])}
cnp_priority = {rng.randrange(3)}
"""
    return settings


def feedback(rng: Random, control: str, rto: int, interval: int) -> str:
    """Delay some replies, but always answer duplicates when a timer can fire."""
    # Swift's window can shrink to one packet, so it needs an ACK for each one.
    cadence = rng.randint(1, 3) if rto and control != "swift" else 1
    return f"""[flow.traffic.roce]
congestion_control = "{control}"
retransmit_timeout_ns = {rto}
ack_every_packets = {cadence}
ack_size_bytes = {rng.choice([40, 64, 128])}
duplicate_ack = {str(bool(rto or rng.getrandbits(1))).lower()}
nack_interval_ns = {rng.choice([0, interval, 500000])}
feedback_priority = {rng.randrange(3)}
"""


def hpcc_options(rng: Random, mtu: int, rate: int, frame: int) -> str:
    """Try turns longer than a base RTT, short tails and delayed feedback."""
    rto = rng.choice([0, max(2000, 3 * frame), 10_000, 30_000, 100_000])
    options = feedback(rng, "hpcc", rto, 1000)
    options += f"""[flow.traffic.hpcc]
base_rtt_ns = {rng.choice([frame, 4 * frame, 5000, rng.randint(1000, 30000)])}
int_bytes_per_hop = {rng.choice([0, 1, 8, 12, 24])}
"""
    if rng.getrandbits(1):
        options += f"""ai_bytes = {rng.randint(1, mtu)}
target_ppm = {rng.randint(500000, 1000000)}
max_stage = {rng.randint(1, 8)}
min_rate_bps = {rng.choice([1, 100000001, rate // 4])}
max_rate_bps = {rng.choice([rate // 2, rate - 1, 2 * rate])}
"""
    return options


def swift_options(rng: Random, mtu: int, rate: int, frame: int) -> str:
    """Vary the limiting pool and make some drains coincide with arrivals."""
    rto = rng.choice([0, frame, 4 * frame, 10_000, 30_000, 100_000])
    options = feedback(rng, "swift", rto, frame)
    options += f"""[flow.traffic.swift]
initial_cwnd_packets = {rng.choice([0.25, 0.75, 1, 2, 4, 8])}
rx_packets = {rng.choice([1, 2, 4, 64])}
rx_service_gbps = {rng.choice([0.125, 1, 2.500000001, rate // 10**9, 100])}
"""
    if rng.getrandbits(1):
        options += f"""rx_bytes = {rng.choice([mtu, 2 * mtu - 1, 8 * mtu])}
rx_target = {rng.randint(1, 31)}
base_target_ns = {rng.choice([0, frame, 4 * frame, 25000])}
hop_ns = {rng.choice([0, 200, 1000])}
flow_scale_ns = {rng.choice([0, 1000, 12000])}
min_cwnd_packets = {rng.choice([0.001, 0.1, 0.25])}
max_cwnd_packets = {rng.choice([8, 16, 1000])}
ai = {rng.choice([0.125, 0.3333333333333333, 1, 2])}
beta = {rng.choice([0, 0.8, 1])}
max_cut = {rng.choice([0.25, 0.5, 0.9])}
ema_alpha = {rng.choice([0.1, 0.25, 0.5, 1])}
"""
    return options


def scenario(
    seed: int,
    mixed: bool,
    discipline: str,
    transport: str = "roce",
) -> str:
    """Several hosts share a trunk. The far host also sends data back."""
    rng = Random(seed)
    hpcc = transport == "hpcc"
    swift = transport == "swift"
    # Change path length after a full cycle of ECN and link controls.
    hops = 2 + (seed // 12) % 3 if hpcc or swift else 3
    leaves = rng.randint(2, 4)
    target = leaves + hops - 2
    hosts = [*range(leaves), target]
    rng.shuffle(hosts)
    rate = rng.choice([8, 11, 16, 25]) * 10**9
    edges = [[i, leaves] for i in range(leaves)]
    edges += [[i, i + 1] for i in range(leaves, target)]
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
    largest = max(*sizes, 128) + (24 * hops if hpcc else 0)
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
        f"edges = {edges}\nhosts = {hosts}",
        seed=seed,
        port_rate=rate,
        link=link,
        switch=switch,
        discipline=discipline,
        capacity=rng.randint(1, 3) if mode == "None" else 0,
    )
    duration = rng.choice([0.00001, 0.0001, 0.0003, 0.001])
    topology = topology.replace("duration = 0.0001", f"duration = {duration}")

    controlled = transport in ("roce-dcqcn", "selective-dcqcn", "dcqcn")
    selective = transport.startswith("selective")

    def stream(
        src: int,
        dst: int,
        kind: str,
        *,
        gbn: bool = False,
        dcqcn: bool = controlled,
    ) -> str:
        mtu = rng.choice(sizes)
        size = mtu * rng.randint(4, 12) - rng.randrange(mtu)
        frame = serialization_ns(mtu, rate)
        start = rng.choice([0, 0, 1, frame])
        params = traffic(size, mtu, start, rng.choice([1, frame]))
        if kind == "RoCE" and hpcc and not gbn:
            params += hpcc_options(rng, mtu, rate, frame)
        elif kind == "RoCE" and swift and not gbn:
            params += swift_options(rng, mtu, rate, frame)
        elif kind == "RoCE":
            if selective and not gbn:
                rto = rng.choice([frame, 4 * frame, 10_000, 30_000, 100_000])
                cadence = 1
            else:
                rto = rng.choice([0, 10_000, 30_000, 100_000])
                cadence = rng.randint(1, 3)
            window = rng.choice([0, 1, mtu, mtu + 1, 3 * mtu])
            if not rto and window:
                window = max(window, (cadence - 1) * mtu + 1)
            cc = "dcqcn" if dcqcn else "none"
            params += f"""[flow.traffic.roce]
congestion_control = "{cc}"
retransmit_timeout_ns = {rto}
window_bytes = {window}
ack_every_packets = {cadence}
ack_size_bytes = {rng.choice([40, 64, 128])}
duplicate_ack = {str(bool(rto or rng.getrandbits(1))).lower()}
nack_interval_ns = {rng.choice([0, 1000, 500000])}
feedback_priority = {rng.randrange(3)}
"""
            if selective and not gbn:
                params += f"""recovery = "selective"
reorder_packets = {rng.choice([1, 2, 3, 4, 8, 64, 65, 32640])}
retry_limit = {rng.choice([1, 2, 3, 8, 16])}
"""
            if dcqcn and window and (rto or cadence == 1) and rng.getrandbits(1):
                params += "variable_window = true\n"
        elif kind == "TCP":
            cc = rng.choice(["TCPReno", "TCPCubic", "DCTCP"])
            params += f'[flow.traffic.tcp]\ncc_algorithm = "{cc}"'
        if dcqcn and kind in ("RoCE", "DCQCN"):
            params += controller(rng, rate, frame, kind == "DCQCN")
        source = flow(kind, params, src, dst)
        return source.replace("graph =", f"priority = {rng.randrange(3)}\ngraph =")

    primary = "DCQCN" if transport == "dcqcn" else "RoCE"
    flows = [stream(i, target, primary) for i in range(leaves)]
    flows += [stream(0, target, primary), stream(target, 0, primary)]
    if hpcc or swift:
        flows.append(stream(target, 0, primary))
    if mixed:
        for src, dst in [(0, target), (target, 0)]:
            flows += [stream(src, dst, "TCP"), stream(src, dst, "PacketDistribution")]
            if selective or hpcc or swift:
                flows.append(stream(src, dst, "RoCE", gbn=True))
            if hpcc or swift:
                flows.append(stream(src, dst, "RoCE", gbn=True, dcqcn=True))
    rng.shuffle(flows)
    return topology + "".join(flows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=Path, required=True)
    parser.add_argument(
        "--traffic",
        required=True,
        choices=[
            "roce",
            "mixed",
            "roce-dcqcn",
            "roce-dcqcn-mixed",
            "dcqcn",
            "dcqcn-mixed",
            "selective",
            "selective-mixed",
            "selective-dcqcn",
            "selective-dcqcn-mixed",
            "hpcc",
            "hpcc-mixed",
            "swift",
            "swift-mixed",
        ],
        help=(
            "Mixed runs add TCP and constant sources. HPCC and Swift also add Go-back-N "
            "with and without DCQCN. The standalone dcqcn and dcqcn-mixed cases need older Days."
        ),
    )
    parser.add_argument("--discipline", choices=DISCIPLINES)
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("--cases", type=int, default=200)
    args = parser.parse_args()
    if args.cases <= 0:
        parser.error("--cases must be positive")
    packets = delivered = drops = marked = nacks = sacks = cnps = resource_nacks = 0
    mixed = args.traffic.endswith("mixed")
    transport = args.traffic.removesuffix("-mixed")
    with TemporaryDirectory() as tmp:
        source, output = Path(tmp) / "incast.toml", Path(tmp) / "ns"
        for seed in range(args.seed, args.seed + args.cases):
            kind = args.discipline or DISCIPLINES[seed % len(DISCIPLINES)]
            config = scenario(seed, mixed, kind, transport)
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
                    nacks += row["kind"] in ("roce_nack", "hpcc_nack", "swift_nack")
                    resource_nacks += row["kind"] == "swift_resource_nack"
                    sacks += row["kind"] == "roce_selective_ack"
                    cnps += row["kind"] == "dcqcn_cnp"
    extra = f", {resource_nacks} resource NACKs" if transport == "swift" else ""
    print(
        f"{args.cases} {args.traffic} {args.discipline or 'all disciplines'} scenarios "
        f"equal byte for byte. {packets} packets, {delivered} delivered, "
        f"{drops} dropped, {marked} marked, {nacks} NACKs, {sacks} selective ACKs, "
        f"{cnps} CNPs{extra}."
    )


if __name__ == "__main__":
    main()
