"""Regenerate tests/reference/days with a prebuilt Days CLI.

Run `uv run --locked python scripts/days_reference.py` after building Days.
See tests/reference/days/README.md for the build and the observation units.
"""

import argparse
import csv
import hashlib
import json
import re
import subprocess
import tomllib
from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

COMMIT = "fa99eb32e57762c635f57904a269093d93f4fcbf"
TARGET = Path.home() / ".local/share/orchestrate/ns.py/artifacts/days-target"
BINARY = TARGET / "release/days"
FIXTURES = Path(__file__).resolve().parents[1] / "tests/reference/days"
PACKET_FILES = ("departures.csv", "arrivals.csv", "packets.csv")


def network(
    topology: str,
    *,
    discipline: str = "FIFO",
    capacity: int = 32,
    switch: str = "",
    link: str = "",
    seed: int = 7,
    port_rate: int | None = 8_000_000_000,
) -> str:
    """At 8 Gbit/s each byte takes 1 ns. Spectrum-X sets its own link rates."""
    port = f"port_rate = {port_rate}" if port_rate is not None else ""
    return f"""seed = {seed}
duration = 0.0001
{topology}
[switch]
{port}
capacity = {capacity}
discipline = "{discipline}"
drop = "TailDrop"
{switch}
{link}
"""


def line(
    *,
    rate_bps: int = 4_000_000_000,
    delay_ns: int = 100,
    capacity: int = 32,
    discipline: str = "FIFO",
    switch: str = "",
    link: str = "",
    seed: int = 7,
) -> str:
    """Two hosts, each on its own switch, with a slower link between switches."""
    return network(
        "edges = [[0, 1]]\nhosts = [0, 1]",
        discipline=discipline,
        capacity=capacity,
        switch=switch,
        seed=seed,
        link=f"""[link]
propagation_ns = {delay_ns}
edge_attributes = [{{ propagation_ns = {delay_ns}, rate_bps = {rate_bps} }}]
{link}""",
    )


def rail(gpus: int, per_server: int) -> str:
    topology = f"""[topology]
category = "SpectrumX"
[topology.spectrum_x]
gpus = {gpus}
gpus_per_server = {per_server}
nics_per_asw = 2
psws = 2
gpu_type = "H100"
nic_rate_bps = 8000000000
uplink_rate_bps = 16000000000
nvlink_rate_bps = 32000000000
link_delay_ns = 100
nvlink_delay_ns = 25
[routing]
policy = "SimAiEcmp"
"""
    return network(topology, port_rate=None)


def traffic(size: int, packet: int = 1000, start_ns: int = 0, interval_ns: int = 1000) -> str:
    """Days needs constant distributions even for ACK-clocked flows."""
    interval = f"{interval_ns / 1e9:.9f}"
    return f"""initial_delay = {start_ns / 1e9:.9f}
size = {size}
arr_dist = {{ type = "Uniform", low = {interval}, high = {interval} }}
pkt_size_dist = {{ type = "DiscreteUniform", low = {packet}, high = {packet} }}
"""


def flow(kind: str, parameters: str, source: int = 0, target: int = 1) -> str:
    return f"""[[flow]]
flow_type = "{kind}"
graph = [[{source}, {target}]]
[flow.traffic]
{parameters}
"""


def tcp(size: int, cc: str, start_ns: int = 0) -> str:
    settings = f'[flow.traffic.tcp]\ncc_algorithm = "{cc}"'
    return traffic(size, start_ns=start_ns) + settings


def roce(size: int, controller: str, options: str = "") -> str:
    settings = f"""[flow.traffic.roce]
congestion_control = "{controller}"
retransmit_timeout_ns = 30000
ack_size_bytes = 64
{options}"""
    return flow("RoCE", traffic(size) + settings)


def collective(
    algorithm: str, ranks: int, size: int, options: str = "", per_server: int = 0
) -> str:
    """One-ns compute stages expose every root release and final join in the CSV."""
    hosts = list(range(ranks))
    if per_server:
        fabric = rail(ranks, per_server)
    else:
        edges = [[host, ranks] for host in hosts]
        fabric = network(f"edges = {edges}\nhosts = {hosts}", link="[link]\npropagation_ns = 100")
    if algorithm in {"RingAllReduce", "AllGather", "ReduceScatter"}:
        options = f"sinks = {hosts[1:] + hosts[:1]}"
    exchange = f"""[[compute]]
name = "start"
hosts = {hosts}
duration_ns = 1
[[collective]]
name = "exchange"
after = "start"
collective_type = "{algorithm}"
flow_type = "TCP"
flow_count = {ranks}
sources = {hosts}
{options}
[collective.traffic]
{traffic(size)}
[collective.traffic.tcp]
cc_algorithm = "TCPReno"
[[compute]]
name = "done"
hosts = {hosts}
duration_ns = 1
after = "exchange"
"""
    return fabric + exchange


def scenarios() -> dict[str, str]:
    """Small deterministic TOML inputs. The JSON retains the exact parsed tables."""
    burst = flow("PacketDistribution", traffic(4000))
    cases = {"fifo": line(capacity=1) + burst}
    step = """ecn_capacity_bytes = 16000
ecn = { kmin_bytes = 2000, kmax_bytes = 2000, pmax = 1 }"""
    ramp = """ecn_capacity_bytes = 16000
ecn = { kmin_bytes = 1000, kmax_bytes = 4000, pmax = 0.75 }"""
    cases["ecn_step"] = line(switch=step) + burst
    cases["ecn_ramp"] = line(switch=ramp, seed=3) + flow("PacketDistribution", traffic(7000))

    # Interleave two sizes on the same NIC. The classes stay backlogged together.
    classes = flow("PacketDistribution", traffic(5000, 1000, 0, 2000))
    classes += flow("PacketDistribution", traffic(4500, 900, 1000, 2000))
    for discipline in ("SP", "DRR", "WRR", "WFQ"):
        key = "priorities" if discipline == "SP" else "weights"
        # The same 1:2 ratio gives WFQ a fractional first tag of 8000/3 bits.
        values = [3, 6] if discipline == "WFQ" else [1, 2]
        bottleneck = line(rate_bps=2_000_000_000, discipline=discipline, switch=f"{key} = {values}")
        cases[discipline.lower()] = bottleneck + classes

    # Two losses in a single flight exercise partial ACKs and recovery exit.
    lossy = line(capacity=1, delay_ns=1000)
    cases["reno"] = lossy + flow("TCP", tcp(12000, "TCPReno"))
    cases["cubic"] = lossy + flow("TCP", tcp(13000, "TCPCubic"))
    cases["dctcp"] = line(switch=step) + flow("TCP", tcp(10000, "DCTCP"))
    dcqcn = """[flow.traffic.dcqcn]
max_rate_gbps = 8
min_rate_gbps = 1
g = 0.25
ai_rate_gbps = 0.125
hai_rate_gbps = 0.5
alpha_resume_interval_ns = 2000
rate_decrease_interval_ns = 2000
rp_timer_ns = 2000
fast_recovery_times = 1
pacing_interval_ns = 1000
cnp_interval_ns = 8000"""
    cases["dcqcn"] = line(switch=step) + flow("DCQCN", traffic(16000) + dcqcn)
    # Lose the third frame while the fourth can still expose the gap.
    cases["roce_go_back_n"] = line(capacity=1) + roce(4000, "none")
    cases["roce_selective"] = line(capacity=1) + roce(
        4000, "none", 'recovery = "selective"\nreorder_packets = 4\nretry_limit = 3'
    )
    cases["hpcc"] = line() + roce(
        8000,
        "hpcc",
        """[flow.traffic.hpcc]
base_rtt_ns = 5000
ai_bytes = 100
target_ppm = 900000
int_bytes_per_hop = 8""",
    )
    cases["swift"] = line() + roce(
        5000,
        "swift",
        """[flow.traffic.swift]
base_target_ns = 1500
hop_ns = 0
initial_cwnd_packets = 2
rx_service_gbps = 8""",
    )

    pfc = """mode = "Pfc"
[link.pfc]
host_links = true
xoff = [2000, 0, 0, 0, 0, 0, 0, 0]
xon = [500, 0, 0, 0, 0, 0, 0, 0]
buffer_capacity = [6000, 0, 0, 0, 0, 0, 0, 0]"""
    credits = """mode = "Credit"
[link.credit]
initial_credits = 2
unit_bytes = 512
coalesce_units = 2"""
    cases["pfc"] = line(link=pfc) + flow("PacketDistribution", traffic(6000))
    cases["link_credits"] = line(link=credits) + burst

    fat_tree = network(
        """[topology]
category = "FatTree"
[topology.fat_tree]
k = 4
hosts_per_edge = 1""",
        link="[link]\npropagation_ns = 100",
    )
    for name, fabric, src, dst in (
        ("ecmp_fat_tree", fat_tree + '[routing]\npolicy = "FatTreeEcmp"\n', 0, 6),
        ("ecmp_rail", rail(4, 2), 1, 2),
    ):
        cases[name] = fabric + "".join(
            flow("TCP", tcp(2000, "TCPReno", start), src, dst) for start in (0, 10000)
        )
    # Every pair of these corners has at least two shortest paths on the torus.
    torus = [[4 * x + y, 4 * x + (y + 1) % 4] for x in range(4) for y in range(4)]
    torus += [[4 * x + y, 4 * ((x + 1) % 4) + y] for x in range(4) for y in range(4)]
    cases["shortest_path"] = network(f"edges = {torus}\nhosts = {list(range(16))}") + "".join(
        flow("PacketDistribution", traffic(1000), src, dst)
        for src, dst in permutations((0, 2, 5, 7, 8, 15), 2)
    )

    # Two full rounds on the four paths available across pods.
    for mode in ("random", "permute"):
        routing = f'[routing]\npolicy = "Spray"\nspray = "{mode}"\n'
        cases[f"spray_{mode}"] = (
            fat_tree + routing + flow("PacketDistribution", traffic(8000), 0, 6)
        )

    # The odd byte makes the last ring chunk and the second tree stripe visible.
    cases["ring_allreduce"] = collective("RingAllReduce", 3, 1501)
    cases["allgather"] = collective("AllGather", 3, 1501)
    cases["reduce_scatter"] = collective("ReduceScatter", 3, 1501)
    cases["all_to_all"] = collective("AllToAll", 3, 1500)
    cases["send_recv"] = collective("SendRecv", 2, 1250)
    cases["double_tree"] = collective("TreeAllReduce", 4, 1001, "tree_channels = 2")
    cases["halving_doubling"] = collective("RecursiveAllReduce", 4, 2000)
    cases["hierarchical"] = collective(
        "HierarchicalAllReduce", 4, 2000, "dimensions = [2, 2]", per_server=2
    )
    cases["nvls"] = collective(
        "NvlsAllReduce",
        3,
        1024,
        "nvls_heads = [1]\nnvls_chunk_bytes = 1024\nreduce_ns = 37",
        per_server=3,
    )
    cases["broadcast"] = collective("Broadcast", 3, 1250, "root_rank = 1")
    cases["seeded_all_to_all"] = collective(
        "AllToAll",
        3,
        400,
        """[collective.alltoall]
seed = 7
matrix = 0
group = 0
transpose = false
experts = 6
tokens = 2
topk = 2
bytes_per_copy = 100
skew = "Uniform"
""",
    )
    cases["nvlink"] = collective("SendRecv", 2, 2000, per_server=2)
    return cases


type Row = dict[str, str]
type Record = dict[str, object]
type Endpoint = tuple[str, int]


def run_days(binary: Path, source: Path, out: Path, horizon: int | None = None) -> Row:
    command = [
        str(binary),
        str(source),
        "--engine",
        "scalar",
        "--observe",
        "full",
        "--output",
        str(out),
        "--quiet",
    ]
    if horizon is not None:
        command.extend(["--exclusive-horizon-ns", str(horizon)])
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, timeout=10)
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    if summary["git_revision"] != COMMIT:
        raise ValueError(f"Expected Days {COMMIT}, got {summary['git_revision']}")
    if summary["engine"] != "scalar" or summary["observation_mode"] != "Full":
        raise ValueError(f"Expected full scalar observations for {source.name}")
    if omitted := summary.get("omitted"):
        raise ValueError(f"Missing observations for {source.name}: {omitted}")
    scalar = summary["records"][0]
    # A completed RoCE flow still owns a zero-byte pacing timer descriptor.
    if horizon is None and int(scalar["pending_events"]):
        raise ValueError(f"{source.name} did not drain")
    return scalar


def rows(out: Path, table: str) -> list[Row]:
    with (out / f"{table}.csv").open(encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


def link_order(scenario: dict[str, Any], out: Path) -> list[tuple[Endpoint, Endpoint]]:
    """Days sorts directed physical endpoints, hosts before switches (scenario/ids.rs).

    Include unused ports. The three packet CSVs alone cannot identify those.
    """
    topology = scenario.get("topology", {})
    if "fat_tree" in topology:
        # Days numbers hosts by ordinal within the edge switch, then by edge ID.
        width = topology["fat_tree"]["k"] // 2
        leaves = 2 * width**2
        hosts = leaves * topology["fat_tree"]["hosts_per_edge"]
        attachments = {host: host % leaves for host in range(hosts)}
        edges = []
        for i in range(leaves):
            pod, row = divmod(i, width)
            for j in range(width):
                edges.append((i, leaves + pod * width + j))
                edges.append((leaves + i, 2 * leaves + row * width + j))
    elif "spectrum_x" in topology:
        # All rail fixtures fit in one segment, with one leaf per GPU index.
        rail = topology["spectrum_x"]
        leaves = rail["gpus_per_server"]
        attachments = {gpu: gpu % leaves for gpu in range(rail["gpus"])}
        edges = [(leaf, leaves + spine) for leaf in range(leaves) for spine in range(rail["psws"])]
    else:
        attachments = {host: host for host in scenario["hosts"]}
        edges = scenario["edges"]

    cables = [(("host", h), ("switch", s)) for h, s in attachments.items()]
    cables.extend((("switch", a), ("switch", b)) for a, b in edges)
    links = set(cables) | {(b, a) for a, b in cables}
    # Local notifications add a directed lane per ordered GPU pair. They have
    # no egress queue and share the sending host's logical process.
    if "collective" in scenario:
        for row in rows(out, "collective"):
            if row["stage_kind"] == "notify":
                source, target = int(row["node_id"]), int(row["target_node"])
                links.add((("host", source), ("host", target)))
    return sorted(links)


def network_ids(scenario: dict[str, Any], out: Path) -> Record:
    """Join the physical link order to Days' actual egress LP declarations."""
    order = link_order(scenario, out)
    link_ids = {pair: i for i, pair in enumerate(order)}
    ports = {int(r["egress_link"]): r for r in rows(out, "fifo") if r["egress_link"]}
    rail = scenario.get("topology", {}).get("spectrum_x", {})

    def owner(source: Endpoint, target: Endpoint) -> int:
        # These hosts have consecutive IDs starting at zero and precede the ports.
        if source[0] == "host":
            return source[1]
        return int(ports[link_ids[source, target]]["node_id"])

    nodes = []
    links = []
    for link, (source, target) in enumerate(order):
        sending_lp = owner(source, target)
        if source[0] == target[0] == "host":
            rate = rail["nvlink_rate_bps"]
            delay = 2 * rail["nvlink_delay_ns"]
        else:
            kind, number = source
            node = {"id": sending_lp, kind: number, "egress_link": link}
            if kind == "switch":
                node["queue_id"] = int(ports[link]["queue_id"])
            nodes.append(node)
            # Host attachments and switch cables have symmetric rates and delays.
            egress = link if link in ports else link_ids[target, source]
            rate = int(ports[egress]["rate_bps"])
            delay = int(ports[egress]["propagation_ns"])
        # The descriptor names the reverse port. A packet's actual arrival LP
        # at that switch is selected by the next egress along its route.
        links.append(
            {
                "id": link,
                "source_lp": sending_lp,
                "target_lp": owner(target, source),
                "rate_bps": rate,
                "propagation_ns": delay,
            }
        )
    return {"logical_processes": nodes, "links": links}


def fields(row: Row, names: str) -> Record:
    """Keep selected CSV fields, turning counts and times back into integers."""
    return {
        key: int(value) if value.isdecimal() else value
        for key in names.split()
        if (value := row[key])
    }


def payload_id(block: str) -> int:
    """Read a PayloadId from a packet or event in Days' saved state."""
    return int(block.split("PayloadId(")[1].split(",")[0])


def packet_headers(state: str) -> dict[int, Record]:
    """Join sequence and ACK numbers from the exported state, absent in packets.csv."""
    packets = state.split("observed_packets: [")[1].split("departures: [")[0]
    headers: dict[int, Record] = {}
    for block in packets.split("PacketDescriptor {")[1:]:
        headers[payload_id(block)] = {
            key: json.loads(value)
            for key, value in re.findall(
                r"\b(sequence|psn|retransmission|acknowledgment|sent_time_ns|t1_ns|"
                r"echoed_sent_time_ns|payload_bytes|sack_bitmap|sack_offset|"
                r"trigger_offset): (true|false|-?\d+),",
                block,
            )
        }
    return headers


def packet_trace(out: Path, name: str) -> Record:
    """Preserve per-hop observations, including the last arrival of a dropped packet."""
    state = (out / "state.txt").read_text(encoding="utf-8")
    headers = packet_headers(state)
    # Each switch port in these runs has one outbound link. Host links come first
    # on a route and have no physical switch at the transmitting end.
    switches = {
        int(link): int(node)
        for node, link in re.findall(
            r"physical_switch: (\d+),\s+queues: \[\s+SwitchQueueState \{\s+"
            r"egress_link: Some\(\s+LinkId\(\s+(\d+),",
            state,
        )
    }
    choices = {
        int(payload): int(index)
        for payload, index in re.findall(
            r"SprayPacketChoice \{\s+payload: PayloadId\(\s+(\d+),"
            r"\s+\),\s+value: (\d+),",
            state,
        )
    }
    descriptors = {r["payload"]: r for r in rows(out, "packets")}
    departures: dict[str, list[int]] = {}
    arrivals: dict[str, list[int]] = {}
    disposition: dict[str, str] = {}
    for row in rows(out, "departures"):
        departures.setdefault(row["payload"], []).append(int(row["time_ns"]))
    for row in rows(out, "arrivals"):
        payload = row["payload"]
        arrivals.setdefault(payload, []).append(int(row["time_ns"]))
        disposition[payload] = row["disposition"]

    trace = []
    paths: dict[int, Record] = {}
    last_ack: dict[int, int] = {}
    for payload, times in departures.items():
        row = descriptors[payload]
        flow_id = int(row["flow"])
        route = [int(link) for link in row["route"].split(";")]
        packet = fields(row, "payload flow kind size_bytes ecn_marked")
        packet.update(headers[int(payload)])
        packet["route"] = route
        if row["kind"].endswith("_ack"):
            last_ack[flow_id] = arrivals[payload][-1]
        if name.startswith("ecmp_"):
            pair = paths.setdefault(flow_id, {"flow": flow_id})
            direction = "forward" if row["kind"] == "tcp_data" else "reverse"
            pair[f"{direction}_switches"] = [switches[link] for link in route[1:]]
        if name.startswith("spray_"):
            packet["path_index"] = choices[int(payload)]
            packet["switches"] = [switches[link] for link in route[1:]]
        packet["departures_ns"] = times
        packet["arrivals_ns"] = arrivals[payload]
        packet["disposition"] = disposition[payload]
        trace.append(packet)
    observed: Record = {"packets": trace}
    if last_ack:
        observed["last_ack_ns"] = [last_ack[i] for i in range(len(last_ack))]
    if paths:
        observed["flow_paths"] = list(paths.values())
    if choices:
        observed["spray_flow_key"] = int(state.split("flow_key: ")[1].split(",")[0])
    return observed


def service(out: Path, name: str) -> list[Record]:
    """Read the service order on the slow middle link."""
    descriptors = {row["payload"]: row for row in rows(out, "packets")}
    link = next(iter(descriptors.values()))["route"].split(";")[1]
    port = next(r["node_id"] for r in rows(out, "fifo") if r["egress_link"] == link)
    details: dict[str, Record] = {}
    if name in {"drr", "wrr", "wfq"}:
        for row in rows(out, name):
            if row["node_id"] != port:
                continue
            if name == "wfq":
                if row["kind"] == "select":
                    details[row["payload"]] = fields(row, "finish_tag")
            else:
                key = "after_deficits_bytes" if name == "drr" else "after_packets_sent"
                details[row["selected_payload"]] = {
                    key: [int(value) for value in row[key].split(";")]
                }
    order = []
    for row in rows(out, "departures"):
        if row["link"] == link:
            payload = row["payload"]
            event = fields(row, "time_ns payload")
            event.update(fields(descriptors[payload], "flow size_bytes"))
            if details:
                event.update(details[payload])
            order.append(event)
    return order


def collective_progress(out: Path) -> Record:
    """Record the last prerequisite of each stage and the release of each rank."""
    stages = []
    reductions = []
    messages = []
    completion: dict[int, int] = {}
    for row in rows(out, "collective"):
        if row["activated"] != "1":
            continue
        start = int(row["time_ns"])
        if row["stage_kind"] == "compute":
            if row["duration_ns"] == "1":
                completion[int(row["rank"])] = start
            else:
                reductions.append({"start_ns": start, **fields(row, "node_id duration_ns")})
            continue
        if row["seeded_matrix"]:
            messages.append(
                {
                    "source": int(row["node_id"]),
                    "target": int(row["target_node"]),
                    "size_bytes": int(row["chunk_bytes"]),
                }
            )
        stages.append(
            {
                "start_ns": start,
                "source": int(row["node_id"]),
                "target": int(row["target_node"]),
                **fields(
                    row,
                    "flow_id stage_kind collective_phase step channel "
                    "chunk_offset_bytes chunk_bytes duration_ns",
                ),
            }
        )
    observed: Record = {
        "stages": stages,
        "completion_ns": [completion[i] for i in range(len(completion))],
    }
    if reductions:
        observed["reductions"] = reductions
    if messages:
        observed["messages"] = messages
    return observed


def state_before(binary: Path, source: Path, horizon: int) -> str:
    """Replay the same input up to, but excluding, horizon in nanoseconds."""
    folder = source.parent / str(horizon)
    run_days(binary, source, folder, horizon)
    return (folder / "state.txt").read_text(encoding="utf-8")


def credit_returns(binary: Path, source: Path, out: Path) -> list[dict[str, int]]:
    """Capture out-of-band returns, which have no wire CSV rows."""
    grants = []
    for row in rows(out, "fifo"):
        if row["kind"] != "schedule":
            continue
        # In this run each service start releases the whole two-unit pool.
        sent = int(row["time_ns"])
        state = state_before(binary, source, sent + 1)
        (grant,) = [
            packet for packet in state.split("PacketDescriptor {") if "CreditReturnHeader" in packet
        ]
        pending = state.split("pending_events: [")[1].split("Event {")[1:]
        event = next(e for e in pending if payload_id(e) == payload_id(grant))
        grants.append(
            {
                "data_payload": int(row["payload"]),
                "controlled_link": int(grant.split("LinkId(")[1].split(",")[0]),
                "credits": int(grant.split("credits: ")[1].split(",")[0]),
                "sent_ns": sent,
                "arrival_ns": int(event.split("time_ns: ")[1].split(",")[0]),
            }
        )
    return grants


def feedback_samples(binary: Path, source: Path, out: Path, name: str) -> list[Record]:
    """Days has no HPCC/Swift transition CSV. Replay each ACK to its exact time."""
    if name == "hpcc":
        keys = (
            "snd_una window_bytes reference_window_bytes current_rate_bps smoothed_u_q32 inc_stage"
        )
    else:
        keys = "snd_una fcwnd_q16 ncwnd_q16 inter_packet_gap_ns smoothed_rtt_ns smoothed_delay_ns"

    samples = []
    for row in rows(out, "arrivals"):
        if row["disposition"] != "feedback":
            continue
        time = int(row["time_ns"])
        # These are single-sender runs. The exclusive cutoff includes this ACK.
        sender = state_before(binary, source, time + 1).split("tcp_receivers:", 1)[0]
        values = dict(re.findall(r"^\s*(\w+): (\d+),$", sender, re.MULTILINE))
        sample = fields(row, "time_ns payload")
        sample.update(fields(values, keys))
        if name == "hpcc":
            # Before delivery, the returning ACK still carries its per-hop stamps.
            before = state_before(binary, source, time)
            ack = next(
                block
                for block in before.split("HpccPacketInt {")[1:]
                if payload_id(block) == int(row["payload"])
            )
            sample["hops"] = [
                {"qlen_bytes": int(q), "ts_ns": int(t), "tx_bytes": int(b)}
                for q, t, b in re.findall(
                    r"qlen_bytes: (\d+),\s+ts_ns: (\d+),\s+tx_bytes: (\d+),",
                    ack.split("],", 1)[0],
                )
            ]
        samples.append(sample)
    return samples


def packet_progress(binary: Path, source: Path, out: Path, name: str) -> Record:
    observed = packet_trace(out, name)
    if name in {"fifo", "sp", "drr", "wrr", "wfq"}:
        observed["service"] = service(out, name)
    if (out / "aqm.csv").exists():
        observed["aqm"] = [
            fields(
                row,
                "time_ns node_id payload_id queued_bytes_before "
                "packet_size_bytes ecn_before ecn_after action",
            )
            for row in rows(out, "aqm")
        ]
    if name == "pfc":
        observed["pfc"] = [
            fields(
                row,
                "time_ns node_id kind controlled_link priority control_action "
                "before_occupancy_bytes after_occupancy_bytes",
            )
            for row in rows(out, "pfc")
            if row["control_action"]
        ]
    if name == "link_credits":
        observed["credit_returns"] = credit_returns(binary, source, out)
    if name in {"reno", "cubic", "dctcp"}:
        keys = (
            "time_ns kind flight_bytes acked_bytes rtt_ns acknowledgment "
            "recovery_high_input before_cwnd_bytes after_cwnd_bytes "
            "after_ssthresh_bytes after_phase after_dupacks after_recovery_high "
            "after_ca_credit"
        )
        if name == "cubic":
            keys += " after_cwnd_scaled after_w_max_scaled after_epoch_ns after_srtt_ns after_k_ns"
        if name == "dctcp":
            keys += " ece after_alpha after_window_end after_bytes_acked after_bytes_marked"
        observed["tcp"] = [fields(row, keys) for row in rows(out, "tcp")]
    if name == "dcqcn":
        observed["dcqcn"] = [
            fields(
                row,
                "time_ns kind bound_ns frozen alpha_ticks increase_fires "
                "decrease_cuts after_alpha_q63 after_current_rate_bps "
                "after_target_rate_bps after_stage",
            )
            for row in rows(out, "dcqcn")
        ]
    if name in {"hpcc", "swift"}:
        observed["feedback"] = feedback_samples(binary, source, out, name)
    return observed


def generate(binary: Path, name: str, config: str) -> tuple[str, dict[str, bytes]]:
    scenario = tomllib.loads(config)
    with TemporaryDirectory() as tmp:
        source = Path(tmp) / f"{name}.toml"
        source.write_text(config, encoding="utf-8")
        out = Path(tmp) / "result"
        counts = run_days(binary, source, out)
        exports = {file: (out / file).read_bytes() for file in PACKET_FILES}
        ids = network_ids(scenario, out)
        observed = fields(
            counts,
            "sourced_packets sourced_bytes received_packets "
            "received_bytes dropped_packets dropped_bytes",
        )
        if "collective" in scenario:
            observed.update(collective_progress(out))
        else:
            observed.update(packet_progress(binary, source, out, name))
    fixture = {
        "protocol": name,
        "days_commit": COMMIT,
        "engine": "scalar",
        "observe": "full",
        "scenario": scenario,
        **ids,
        "csv_sha256": {file: hashlib.sha256(data).hexdigest() for file, data in exports.items()},
        "observed": observed,
    }
    return json.dumps(fixture, indent=2) + "\n", exports


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=Path, default=BINARY, help="Days executable")
    parser.add_argument("--output", type=Path, default=FIXTURES)
    args = parser.parse_args()
    fixtures = {}
    for name, config in scenarios().items():
        content, exports = generate(args.days.resolve(), name, config)
        if len(content.encode()) >= 100_000:
            raise ValueError(f"{name}.json must be smaller than 100 kB")
        fixtures[name] = content, exports
    args.output.mkdir(parents=True, exist_ok=True)
    for name, (content, exports) in fixtures.items():
        (args.output / f"{name}.json").write_text(content, encoding="utf-8")
        directory = args.output / name
        directory.mkdir(exist_ok=True)
        for file, data in exports.items():
            (directory / file).write_bytes(data)
    print(f"Wrote {len(fixtures)} Days fixtures to {args.output}")


if __name__ == "__main__":
    main()
