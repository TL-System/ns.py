"""Compare sprayed fat trees and rail fabrics with Days scalar, outside pytest.

Use --days BIN --seed N --cases M. Replay a failure with its mode, seed and --cases 1.
"""

import argparse
import re
import subprocess
import tomllib
from collections import Counter
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

import networkx as nx
import simpy

from ns.flow.cc import TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow
from ns.packet.constant import ConstantSource
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.packet.packet import Packet
from ns.packet.roce_generator import SelectiveRoCE
from ns.packet.roce_sink import SelectiveRoCESink
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.scheduler.credit import Credit
from ns.topos import fattree, rail, routing
from ns.topos.network import Network
from ns.utils.recorder import Recorder, Tap
from ns.utils.schedule import seconds, to_ns
from scripts.compare_days import Flow as FlowKey
from scripts.compare_days import Table, Transport, first_difference, flow_key, marking, pause_policy
from scripts.days_reference import flow, network, traffic
from tests.exact.random_fabric import DISCIPLINES
from tests.exact.random_rail import link_control, message
from tests.topos.test_days_network import observe_path, observe_spray

MODES = ("random", "permute", "ecmp", "feedback")


def scenario(seed: int, mode: str) -> str:
    """Make several flows in each direction and an extra source of contention."""
    rng = Random(seed)
    discipline = DISCIPLINES[seed % len(DISCIPLINES)]
    control = ("None", "Pfc", "Credit")[seed % 3]
    mtu = rng.choice([256, 512, 1000, 1500])
    gbps = rng.choice([8, 11, 16, 25, 40])
    delay = rng.randint(1, 500)
    link = link_control(rng, control, mtu, mtu)

    # A fat tree has one common bit rate. A rail fabric has separate rates
    # for NIC links and uplinks, and sets the propagation delay in its topology.
    rate = None
    if seed % 2:
        k = rng.choice([4, 6])
        per_edge = rng.randint(1, 2)
        hosts = k * k // 2 * per_edge
        topology = f"""[topology]
category = "FatTree"
[topology.fat_tree]
k = {k}
hosts_per_edge = {per_edge}
"""
        rate = gbps * 10**9
        link = f"[link]\npropagation_ns = {delay}\n" + link.removeprefix("[link]\n")
    else:
        hosts = rng.choice([4, 8, 12])
        topology = f"""[topology]
category = "SpectrumX"
[topology.spectrum_x]
gpus = {hosts}
gpus_per_server = 2
nics_per_asw = 2
psws = {rng.randint(1, 4)}
gpu_type = "H100"
nic_rate_bps = {gbps * 10**9}
uplink_rate_bps = {rng.choice([3, 7, 13, 20, 50]) * 10**9}
nvlink_rate_bps = 2400000000000
link_delay_ns = {delay}
nvlink_delay_ns = 25
"""
    topology += f'[routing]\npolicy = "Spray"\nspray = "{mode}"\n'
    if mode in ("ecmp", "feedback"):
        # Sometimes there are fewer entropy values than paths. With feedback a
        # flow has to come back to the same value while it is held.
        most = 8 if mode == "feedback" else 64
        topology += f"entropy_count = {rng.randint(1, most)}\n"
    longer = 1
    if mode == "feedback":
        longer = rng.randint(4, 10)
        topology += f"hold_ns = {rng.randint(1, 200) * 1000}\n"
        topology += f"saturated_pct = {rng.randint(rng.choice([1, 50, 100]), 100)}\n"

    # Allow drops only when the fabric has no flow control. Marking replaces
    # the waiting limit in packets with a limit in bytes.
    capacity = rng.randint(1, 3) if control == "None" else 0
    switch = ""
    if discipline != "FIFO":
        table = "priorities" if discipline == "SP" else "weights"
        switch = f"{table} = {[rng.randint(1, 5) for _ in range(3)]}\n"

    kinds = ["constant", "TCPReno", "TCPCubic", "selective"]
    if mode == "feedback" or rng.randrange(4):
        kinds.extend(["DCTCP", "selective-dcqcn", "cnp"])
        limit = capacity * mtu if capacity else 256000
        switch += f"""ecn_capacity_bytes = {limit}
ecn = {{ kmin_bytes = {mtu // 2}, kmax_bytes = {min(limit, 2 * mtu)}, pmax = 0.5 }}
"""
    config = network(
        topology,
        seed=seed,
        discipline=discipline,
        capacity=capacity,
        switch=switch,
        link=link,
        port_rate=rate,
    )

    # Let TCP's one-second timer expire on short queues. In shorter runs
    # a packet may still be on the card or in flight at the cutoff.
    if capacity or mode == "feedback":
        config = config.replace("duration = 0.0001", "duration = 1.001")

    a, b, c = rng.sample(range(hosts), 3)
    pairs = [(a, b), (b, a), (a, b), (b, a)]
    pairs.extend((c, b) for _ in kinds[4:])
    rng.shuffle(kinds)
    for (src, dst), kind in zip(pairs, kinds, strict=True):
        if kind == "constant":
            params = traffic(longer * 8 * mtu, mtu, interval_ns=rng.choice([1, 100, 1000]))
            config += flow("PacketDistribution", params, src, dst)
        elif kind == "selective-dcqcn":
            # Reliable DCQCN echoes congestion on selective ACKs. The
            # unreliable source ("cnp") sends separate notifications.
            params = traffic(longer * rng.randint(4 * mtu, 8 * mtu), mtu)
            params += f"""[flow.traffic.roce]
congestion_control = "dcqcn"
recovery = "selective"
reorder_packets = 8
retry_limit = 4
retransmit_timeout_ns = {rng.choice([5000, 10000, 30000])}
feedback_priority = 1
[flow.traffic.dcqcn]
max_rate_gbps = {gbps}
"""
            config += flow("RoCE", params, src, dst)
        else:
            config += message(rng, src, dst, kind, mtu, gbps, longer)
    return config


def build(env: simpy.Environment, config: Table, flows: list[FlowKey]) -> Network:
    """Use all links, including idle ones, to reproduce Days' port numbers."""
    switch = config["switch"]
    link = config.get("link", {})
    topology = config["topology"]
    if "fat_tree" in topology:
        tree = topology["fat_tree"]
        graph = fattree.build(tree["k"])

        # The builder fills each rack. Keep just the first one or two hosts.
        for node, layer in nx.get_node_attributes(graph, "layer").items():
            if layer == "edge":
                hosts = sorted(v for v in graph[node] if graph.nodes[v]["type"] == "host")
                graph.remove_nodes_from(hosts[tree["hosts_per_edge"] :])
        rate = switch["port_rate"]
        delay = seconds(link["propagation_ns"])
    else:
        fabric = topology["spectrum_x"]
        graph = rail.build(
            fabric["gpus"], fabric["gpus_per_server"], fabric["nics_per_asw"], fabric["psws"]
        )
        for _, _, edge in graph.edges(data=True):
            if edge["type"] == "rail_spine":
                edge["rate"] = fabric["uplink_rate_bps"]
        rate = fabric["nic_rate_bps"]
        delay = seconds(fabric["link_delay_ns"])

    # A scheduling class depends on the flow ID alone. A pause uses the
    # priority of the flow or its feedback, which can differ from that class.
    weights = switch.get("weights") or switch.get("priorities") or [1]

    def classify(packet: Packet) -> int:
        assert isinstance(packet.flow_id, int)
        return packet.flow_id % len(weights)

    pfc = credit = None
    if "pfc" in link:
        delays = [delay] * (2 * graph.number_of_edges())
        pfc = pause_policy(link["pfc"], flows, delays)
    if "credit" in link:
        credit = Credit(**link["credit"], reverse_delay=delay)

    return Network(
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
    )


def attach(
    net: Network,
    rec: Recorder,
    fid: int,
    key: FlowKey,
    data: Tap,
    reply: list[int],
    counts: Counter[str],
) -> None:
    """Connect one sender and receiver through the host's shared card."""
    env = rec.env
    src, dst = net.hosts[key.source], net.hosts[key.target]
    size = key.termination[1]
    mtu = key.packet_size
    start = seconds(key.start_ns)

    if key.transport == Transport.CONSTANT:
        dst.receivers[fid] = PacketSink(env)
        source = ConstantSource(
            src, mtu, seconds(key.interval_ns), size=size, initial_delay=start, flow_id=fid
        )
        source.out = data
        return

    # The card itself builds each reliable RoCE frame at service time.
    stream = Flow(fid, key.source, key.target, size=size, start_time=start)
    if key.roce:
        pair = key.roce
        receiver = SelectiveRoCESink(
            env, host=dst, size=size, mtu=mtu, reorder_packets=pair.reorder_packets
        )
        sender = SelectiveRoCE(
            env,
            stream,
            host=src,
            sink=receiver,
            rto=seconds(pair.retransmit_timeout_ns),
            priority=key.priority,
            retry_limit=pair.retry_limit,
            cc=key.dcqcn.cc if key.dcqcn else None,
        )
        sender.on_frame = data.put
        receiver.out = rec.source(dst.tx, route=reply)
        return

    if key.dcqcn:
        sink = DCQCNSink(env, host=dst)
        paced = DCQCNSource(
            env,
            stream,
            key.dcqcn.cc,
            host=src,
            sink=sink,
            mtu=mtu,
            pacing_interval=seconds(key.interval_ns),
        )
        paced.out = data
        sink.out = rec.source(dst.tx, route=reply)
        return

    # A retransmission keeps its byte offset but takes another turn.
    offsets: set[int] = set()

    def send(packet: Packet) -> None:
        counts["tcp retries"] += packet.packet_id in offsets
        offsets.add(packet.packet_id)
        data.put(packet)

    if key.transport == Transport.RENO:
        cc = TCPReno(mss=mtu, cwnd=2 * mtu)
    elif key.transport == Transport.CUBIC:
        cc = TCPCubic(mss=mtu, cwnd=mtu)
    else:
        cc = DCTCP(mss=mtu)
    tcp = TCPPacketGenerator(env, stream, cc, host=src)
    dst.receivers[fid] = ack = TCPSink(env, host=dst)
    tcp.out = Tap(send)
    ack.out = rec.source(dst.tx, route=reply, kind="tcp_ack")


def count_echoes(receive: Callable[[Packet], None], counts: Counter[str]) -> Tap:
    """Count holds at the sender, leaving out marks whose replies were lost."""

    def put(packet: Packet) -> None:
        if packet.ece or packet.kind == "dcqcn_cnp":
            assert packet.spray_value is not None
            counts["holds"] += 1
        receive(packet)

    return Tap(put)


def simulate(config: Table, keys: list[int], output: Path) -> Counter[str]:
    """Read just the input and Days' flow keys before writing the three CSVs."""
    env = simpy.Environment()
    rec = Recorder(env)
    flows = sorted(map(flow_key, config["flow"]))
    net = build(env, config, flows)
    policy = config["routing"]
    mode = policy["spray"]
    entropy_count = policy.get("entropy_count")
    seed = config["seed"]
    counts = Counter[str]()

    # Network creates hosts in Days' order. A fat tree's host node names
    # differ from their numbers in the scenario.
    hosts = list(net.hosts)
    for fid, (stream, key) in enumerate(zip(flows, keys, strict=True)):
        src, dst = hosts[stream.source], hosts[stream.target]
        assert isinstance(src, int) and isinstance(dst, int)
        paths = routing.all_shortest_paths(net.graph, src, dst)
        net.spray(
            fid,
            paths,
            mode=mode,
            seed=seed,
            flow_key=key,
            entropy_count=entropy_count,
            hold=seconds(policy["hold_ns"]) if mode == "feedback" else None,
            saturated_pct=policy.get("saturated_pct"),
        )

        # Observe the real switch outputs. Replies always take path zero
        # from receiver to sender, even after a retransmission.
        tcp = stream.transport in (Transport.RENO, Transport.CUBIC, Transport.DCTCP)
        data = observe_spray(
            net,
            rec,
            fid,
            paths,
            key,
            mode,
            seed,
            entropy_count=entropy_count,
            kind="tcp_data" if tcp else None,
            card=stream.roce is not None,
        )
        reply = routing.all_shortest_paths(net.graph, dst, src)[0]
        reverse = observe_path(net, rec, fid, reply, feedback=True)
        attach(net, rec, fid, stream._replace(source=src, target=dst), data, reverse, counts)
        senders = net.hosts[src].senders
        if mode == "feedback" and fid in senders:
            senders[fid] = count_echoes(senders[fid].put, counts)

    # Include events at the final nanosecond as Days does.
    env.run(until=seconds(to_ns(config["duration"]) + 1))
    rec.write(output)
    counts[mode] += 1
    counts[config["topology"]["category"]] += 1
    counts["packets"] = len(rec.packets)
    counts["drops"] = sum(row[2] == "dropped" for row in rec.arrivals)
    counts["marks"] = sum(row.marked for row in rec.packets.values())
    counts.update(row.kind for row in rec.packets.values())

    # Each send uses up one position of the permutation, and so does each skip.
    if mode == "feedback":
        positions = sum(
            spray.cursor for host in net.hosts.values() for spray in host.spray_feedback.values()
        )
        counts["skips"] = positions - sum(row.kind.endswith("data") for row in rec.packets.values())
    return counts


def compare(days: Path, seed: int, mode: str) -> Counter[str] | None:
    """Count a scenario only after all three files agree byte for byte."""
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        source = folder / "spray.toml"
        expected, actual = folder / "days", folder / "ns"
        text = scenario(seed, mode)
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

        # Only an input refused at compile time may be skipped.
        if result.returncode == 1 and result.stderr.startswith("error: failed to lower "):
            print(f"seed={seed} refused: {result.stderr.strip()}")
            return None
        if result.returncode:
            raise SystemExit(
                f"seed={seed}\n{text}\nDays exited {result.returncode}: {result.stderr}"
            )

        # Days keeps one key per sorted flow in the spray state. No packet
        # choice or CSV row from Days enters the Python simulation.
        state = (expected / "state.txt").read_text(encoding="utf-8")
        keys = [int(k) for k in re.findall(r"SprayFlowState \{\s+flow_key: (\d+),", state)]
        config = tomllib.loads(text, parse_float=Decimal)
        try:
            counts = simulate(config, keys, actual)
        except Exception as error:
            error.add_note(f"seed={seed}\n{text}")
            raise

        diff = first_difference(expected, actual)
        if diff is not None:
            raise SystemExit(f"seed={seed}\n{text}\n{diff}")
        return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261227)
    parser.add_argument("--cases", type=int, default=200)
    parser.add_argument("--mode", choices=MODES, help="Use just this mode (default: cycle).")
    args = parser.parse_args()
    if args.cases <= 0:
        parser.error("--cases must be positive")

    totals = Counter[str]()
    refused = 0
    for seed in range(args.seed, args.seed + args.cases):
        # Six consecutive seeds cover both topologies and all three link controls.
        mode = args.mode or MODES[(seed // 6) % len(MODES)]
        counts = compare(args.days, seed, mode)
        if counts is None:
            refused += 1
        else:
            totals.update(counts)

    print(
        f"{args.cases - refused} sprayed networks equal byte for byte, {refused} refused. "
        f"{totals['FatTree']} fat trees, {totals['SpectrumX']} rail fabrics, "
        f"{totals['random']} random, {totals['permute']} permute, "
        f"{totals['ecmp']} ecmp, {totals['feedback']} feedback. "
        f"{totals['packets']} packets, {totals['drops']} drops, "
        f"{totals['marks']} marks or echoes, {totals['holds']} holds or renewals, "
        f"{totals['skips']} skips, "
        f"{totals['tcp retries']} TCP retries, "
        f"{totals['roce_selective_ack']} selective ACKs, {totals['dcqcn_cnp']} CNPs."
    )


if __name__ == "__main__":
    main()
