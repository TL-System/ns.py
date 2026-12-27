"""Compare seeded rail ECMP networks with fresh Days scalar runs outside pytest.

Use --days BIN --seed N --cases M. To replay a failure, use its seed and --cases 1.
"""

import argparse
import subprocess
import tomllib
from collections import Counter
from decimal import Decimal
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

import simpy

from ns.flow.cc import TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator, SelectiveRoCE
from ns.packet.roce_sink import RoCESink, SelectiveRoCESink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.scheduler.credit import Credit
from ns.topos import rail
from ns.topos.network import Network
from ns.utils.recorder import Recorder
from ns.utils.schedule import seconds, to_ns
from scripts.compare_days import Flow as FlowKey
from scripts.compare_days import Table, Transport, first_difference, flow_key, marking, pause_policy
from scripts.days_reference import flow, network, traffic
from tests.exact.random_fabric import DISCIPLINES
from tests.topos.test_days_network import observe_path


def message(rng: Random, src: int, dst: int, kind: str, mtu: int, gbps: int) -> str:
    """Give each message its own flow, sometimes starting in the same nanosecond."""
    params = traffic(rng.randint(3 * mtu, 8 * mtu), mtu, rng.choice([0, 0, 1, 500]))
    if kind in ("TCPReno", "TCPCubic", "DCTCP"):
        transport = "TCP"
        params += f'[flow.traffic.tcp]\ncc_algorithm = "{kind}"'
    elif kind == "cnp":
        transport = "DCQCN"
    else:
        transport = "RoCE"
        control = kind if kind in ("dcqcn", "hpcc") else "none"
        params += f"""[flow.traffic.roce]
congestion_control = "{control}"
retransmit_timeout_ns = {rng.choice([10000, 30000, 50000])}
feedback_priority = {rng.randrange(2)}
"""
        if kind == "selective":
            params += 'recovery = "selective"\nreorder_packets = 8\nretry_limit = 3\n'
        if kind == "hpcc":
            params += f"""[flow.traffic.hpcc]
base_rtt_ns = {rng.randint(3000, 20000)}
int_bytes_per_hop = {rng.choice([1, 8, 12, 24])}
"""

    # Plain DCQCN sends CNPs. RoCE with DCQCN echoes marks on ACKs and NACKs.
    if kind in ("cnp", "dcqcn"):
        params += f"[flow.traffic.dcqcn]\nmax_rate_gbps = {gbps}\n"

    text = flow(transport, params, src, dst)
    return text.replace("graph =", f"priority = {rng.randrange(2)}\ngraph =")


def link_control(rng: Random, mode: str, mtu: int, largest: int) -> str:
    """Set both data and feedback priorities up for lossless transmission."""
    # Leave headroom for traffic still in flight after a PAUSE.
    if mode == "Pfc":
        high = rng.choice([mtu // 2, mtu, 2 * mtu])
        return f"""[link]
mode = "Pfc"
[link.pfc]
host_links = {str(bool(rng.getrandbits(1))).lower()}
xoff = {[high] * 2 + [0] * 6}
xon = {[high // 2] * 2 + [0] * 6}
buffer_capacity = {[32000] * 2 + [0] * 6}
"""

    # Even the largest frame must fit in one link's pool of whole units.
    if mode == "Credit":
        unit = rng.choice([64, 100, 256, 512])
        grant = (largest + unit - 1) // unit + rng.randrange(4)
        return f"""[link]
mode = "Credit"
[link.credit]
unit_bytes = {unit}
initial_credits = {grant}
coalesce_units = {rng.randint(1, grant)}
"""
    return ""


def scenario(seed: int) -> str:
    """Build a SpectrumX scenario with traffic in both directions and a shared NIC."""
    rng = Random(seed)
    segments = rng.randint(1, 3)
    per_server = rng.randint(1, 4)
    nics = rng.randint(2 if segments == 1 else 1, 4)
    servers = segments * nics
    gpus = servers * per_server

    # Days uses separate rates in bits/s but one propagation delay for both tiers.
    gbps = rng.choice([8, 11, 16, 25, 40, 100])
    uplink = rng.choice([3, 7, 13, 20, 50, 80])
    topology = f"""[topology]
category = "SpectrumX"
[topology.spectrum_x]
gpus = {gpus}
gpus_per_server = {per_server}
nics_per_asw = {nics}
psws = {rng.randint(1, 4)}
gpu_type = "H100"
nic_rate_bps = {gbps * 10**9}
uplink_rate_bps = {uplink * 10**9}
nvlink_rate_bps = 2400000000000
link_delay_ns = {rng.randint(1, 500)}
nvlink_delay_ns = 25
[routing]
policy = "SimAiEcmp"
"""

    # The wire size can include up to three 24-byte HPCC stamps.
    mtu = rng.choice([256, 512, 1000, 1500, rng.randint(100, 2000)])
    largest = mtu + 3 * 24
    mode = ("None", "Pfc", "Credit")[seed % 3]
    link = link_control(rng, mode, mtu, largest)

    # With no link control a short queue forces drops and retransmissions.
    discipline = DISCIPLINES[seed % len(DISCIPLINES)]
    capacity = rng.randint(1, 3) if mode == "None" else 0
    switch = ""
    if discipline != "FIFO":
        table = "priorities" if discipline == "SP" else "weights"
        switch += f"{table} = {[rng.randint(1, 5) for _ in range(3)]}\n"

    # Days excludes selective recovery and HPCC from the same scenario.
    kinds = ["TCPReno", "TCPCubic", "go_back_n", "selective" if seed % 2 else "hpcc"]
    if rng.randrange(4):
        kinds.extend(["DCTCP", "dcqcn", "cnp"])
        limit = capacity * largest if capacity else 256000
        switch += f"""ecn_capacity_bytes = {limit}
ecn = {{ kmin_bytes = {mtu // 2}, kmax_bytes = {min(limit, 2 * mtu)}, pmax = 0.5 }}
"""
    config = network(
        topology,
        discipline=discipline,
        capacity=capacity,
        switch=switch,
        link=link,
        seed=seed,
        port_rate=None,
    )

    # Only inter-server messages. Two each way exercise independent source
    # ports for (a, b) and (b, a). Extra senders contend for the NIC at b.
    left, right = rng.sample(range(servers), 2)
    a = left * per_server + rng.randrange(per_server)
    b = right * per_server + rng.randrange(per_server)
    others = [gpu for gpu in range(gpus) if gpu // per_server != right]
    pairs = [(a, b), (b, a), (a, b), (b, a)]
    pairs.extend((rng.choice(others), b) for _ in kinds[4:])
    rng.shuffle(kinds)
    for (src, dst), kind in zip(pairs, kinds, strict=True):
        config += message(rng, src, dst, kind, mtu, gbps)
    return config


def attach(
    net: Network, rec: Recorder, fid: int, key: FlowKey, data: list[int], reply: list[int]
) -> None:
    """Record complete routes at the endpoints, even for packets lost on the way."""
    env = rec.env
    src, dst = net.hosts[key.source], net.hosts[key.target]
    size = key.termination[1]
    mtu = key.packet_size
    stream = Flow(fid, key.source, key.target, size=size, start_time=seconds(key.start_ns))

    # The host creates RoCE frames only when it gives this sender a turn.
    pair = key.roce
    if pair is not None:
        rto = seconds(pair.retransmit_timeout_ns)
        if pair.reorder_packets:
            sink = SelectiveRoCESink(
                env, host=dst, size=size, mtu=mtu, reorder_packets=pair.reorder_packets
            )
            sender = SelectiveRoCE(
                env,
                stream,
                host=src,
                sink=sink,
                rto=rto,
                priority=key.priority,
                retry_limit=pair.retry_limit,
            )
        else:
            cc = key.dcqcn.cc if key.dcqcn else None
            if pair.hpcc:
                cc = pair.hpcc.controller(src.rate)
            sink = RoCESink(env, host=dst, size=size)
            sender = RoCEPacketGenerator(
                env, stream, host=src, sink=sink, mtu=mtu, rto=rto, priority=key.priority, cc=cc
            )
        sender.on_frame = rec.source(route=data).put
        sink.out = rec.source(dst.tx, route=reply)
        return

    # Plain DCQCN and TCP enqueue complete packets on the host.
    if key.dcqcn:
        receiver = DCQCNSink(env, host=dst)
        paced = DCQCNSource(
            env,
            stream,
            key.dcqcn.cc,
            host=src,
            sink=receiver,
            mtu=mtu,
            pacing_interval=seconds(key.interval_ns),
        )
        paced.out = rec.source(src.tx, route=data)
        receiver.out = rec.source(dst.tx, route=reply)
        return

    if key.transport == Transport.RENO:
        controller = TCPReno(mss=mtu, cwnd=2 * mtu)
    elif key.transport == Transport.CUBIC:
        controller = TCPCubic(mss=mtu, cwnd=mtu)
    else:
        controller = DCTCP(mss=mtu)
    tcp = TCPPacketGenerator(env, stream, controller, host=src)
    dst.receivers[fid] = ack = TCPSink(env, host=dst)
    tcp.out = rec.source(src.tx, route=data, kind="tcp_data")
    ack.out = rec.source(dst.tx, route=reply, kind="tcp_ack")


def simulate(config: Table, output: Path) -> Counter[str]:
    """Run the same input through Network, choosing routes before reading any CSV."""
    env = simpy.Environment()
    rec = Recorder(env)
    fabric = config["topology"]["spectrum_x"]
    graph = rail.build(
        fabric["gpus"], fabric["gpus_per_server"], fabric["nics_per_asw"], fabric["psws"]
    )
    for _, _, edge in graph.edges(data=True):
        if edge["type"] == "rail_spine":
            edge["rate"] = fabric["uplink_rate_bps"]

    # Days assigns IDs in sorted flow order. A scheduling class and a PFC
    # priority need not coincide, even for packets from the same sender.
    flows = sorted(map(flow_key, config["flow"]))
    switch = config["switch"]
    weights = switch.get("weights") or switch.get("priorities") or [1]

    def classify(packet: Packet) -> int:
        assert isinstance(packet.flow_id, int)
        return packet.flow_id % len(weights)

    delay = seconds(fabric["link_delay_ns"])
    link = config.get("link", {})
    pfc = credit = None
    if "pfc" in link:
        delays = [delay] * (2 * graph.number_of_edges())
        pfc = pause_policy(link["pfc"], flows, delays)
    if "credit" in link:
        credit = Credit(**link["credit"], reverse_delay=delay)

    rate = fabric["nic_rate_bps"]
    net = Network(
        env,
        graph,
        rate,
        delay,
        server=switch["discipline"],
        weights=weights,
        flow_classes=classify,
        waiting_limit=switch["capacity"],
        ecn=marking(switch, config["seed"], rate),
        pfc=pfc,
        credit=credit,
        telemetry=any(f.roce and f.roce.hpcc for f in flows),
    )

    # One router per run, one pair of paths per flow, including its retries.
    router = rail.ECMP(graph)
    counts = Counter[str]()
    for fid, key in enumerate(flows):
        path, reply = router.routes(key.source, key.target)
        net.route(fid, path, reply)
        forward = observe_path(net, rec, fid, path)
        reverse = observe_path(net, rec, fid, reply, feedback=True)
        attach(net, rec, fid, key, forward, reverse)
        counts["asymmetric"] += reply != path[::-1]

    # Days includes the last nanosecond. SimPy stops just before its deadline.
    env.run(until=seconds(to_ns(config["duration"]) + 1))
    rec.write(output)
    counts["packets"] = len(rec.packets)
    counts["drops"] = sum(row[2] == "dropped" for row in rec.arrivals)
    counts["marks"] = sum(row.marked for row in rec.packets.values())
    counts.update(row.kind for row in rec.packets.values())
    return counts


def compare(days: Path, seed: int) -> Counter[str] | None:
    """Check all three files for one seed. Only a refused input has no counts."""
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        source = folder / "rail.toml"
        expected, actual = folder / "days", folder / "ns"
        text = scenario(seed)
        source.write_text(text, encoding="utf-8")

        result = subprocess.run(
            [
                days,
                source,
                "--engine",
                "scalar",
                "--observe",
                "full",
                "--output",
                expected,
                "--quiet",
            ],
            check=False,
            timeout=60,
            capture_output=True,
            text=True,
        )

        # Keep runtime failures separate from inputs the compiler refuses.
        if result.returncode == 1 and result.stderr.startswith("error: failed to lower "):
            print(f"seed={seed} refused: {result.stderr.strip()}")
            return None
        if result.returncode:
            raise SystemExit(
                f"seed={seed}\n{text}\nDays exited {result.returncode}: {result.stderr}"
            )

        # This input is all ns.py sees. Compare only after it has written its trace.
        config = tomllib.loads(text, parse_float=Decimal)
        counts = simulate(config, actual)
        diff = first_difference(expected, actual)
        if diff is not None:
            raise SystemExit(f"seed={seed}\n{text}\n{diff}")
        return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261227)
    parser.add_argument("--cases", type=int, default=200)
    args = parser.parse_args()
    if args.cases <= 0:
        parser.error("--cases must be positive")

    totals = Counter[str]()
    refused = 0
    for seed in range(args.seed, args.seed + args.cases):
        counts = compare(args.days, seed)
        if counts is None:
            refused += 1
        else:
            totals.update(counts)

    print(
        f"{args.cases - refused} rail networks equal byte for byte, {refused} refused. "
        f"{totals['asymmetric']} flows with different spines, {totals['packets']} packets, "
        f"{totals['drops']} drops, {totals['marks']} marks or echoes, "
        f"{totals['roce_nack'] + totals['hpcc_nack']} NACKs, "
        f"{totals['roce_selective_ack']} selective ACKs, {totals['dcqcn_cnp']} CNPs."
    )


if __name__ == "__main__":
    main()
