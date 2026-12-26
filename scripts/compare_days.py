"""Compare ns.py packet CSVs with a Days reference or a fresh scalar run."""

import argparse
from itertools import pairwise, zip_longest
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import tomllib
from typing import Any, NamedTuple

import networkx as nx
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.host.host import Host
from ns.packet.constant import ConstantSource
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.port.port import Port
from ns.port.wire import Wire
from ns.scheduler.base import Scheduler
from ns.switch.fair import SERVERS
from ns.topos.routing import shortest_path
from ns.utils.recorder import Recorder, Tap
from ns.utils.schedule import Origin, seconds, to_ns
from scripts.days_reference import FIXTURES, PACKET_FILES

type Table = dict[str, Any]
type Endpoint = tuple[str, int]
type Cable = tuple[Endpoint, Endpoint]


class Flow(NamedTuple):
    """Days' explicit flow key, in sort order (src/scenario/compile.rs)."""

    source: int
    target: int
    priority: int
    start_ns: int
    interval_ns: int
    packet_size: int
    termination: tuple[str, int]


class Counts(NamedTuple):
    events: int
    packets: int
    delivered: int
    dropped: int


def constant(dist: Table) -> float:
    if dist.get("low") is None or dist["low"] != dist.get("high"):
        raise ValueError("Only constant packet sizes and intervals are supported.")
    return dist["low"]


def flow_key(flow: Table) -> Flow:
    if flow["flow_type"] != "PacketDistribution":
        raise ValueError("Only PacketDistribution flows are supported.")
    ((src, dst),) = flow["graph"]
    traffic = flow["traffic"]
    if "size" in traffic:
        bound = ("bytes", traffic["size"])
    else:
        bound = ("duration", to_ns(traffic["duration"]))
    return Flow(
        src, dst, flow.get("priority", 0), to_ns(traffic.get("initial_delay", 0)),
        to_ns(constant(traffic["arr_dist"])), int(constant(traffic["pkt_size_dist"])),
        bound,
    )


def links(scenario: Table) -> dict[Cable, tuple[int, int]]:
    """Sort directed endpoints, hosts before switches, as in scenario/ids.rs."""
    link = scenario.get("link", {})
    rate = int(scenario["switch"]["port_rate"])
    delay = link.get("propagation_ns", 0)
    cables = {(("host", h), ("switch", h)): (rate, delay) for h in scenario["hosts"]}
    overrides = link.get("edge_attributes")
    for i, (a, b) in enumerate(scenario["edges"]):
        row = overrides[i] if overrides else {}
        cables[("switch", a), ("switch", b)] = (
            row.get("rate_bps", rate), row.get("propagation_ns", delay)
        )
    cables.update({(b, a): settings for (a, b), settings in cables.items()})
    return dict(sorted(cables.items()))


def switch_port(
    env: simpy.Environment, switch: Table, rate: int, origin: Origin,
) -> Port | Scheduler:
    """Build one egress using the scenario's waiting capacity and class table."""
    kind = switch["discipline"]
    capacity = switch["capacity"]
    if kind == "FIFO":
        return Port(env, rate, origin=origin, waiting_limit=capacity)
    if kind == "SP":
        # Days defaults to one priority when the list is absent or empty.
        values = switch.get("priorities") or [1]
    elif kind in ("DRR", "WRR", "WFQ"):
        values = switch.get("weights")
        if not values:
            raise ValueError(f"{kind} requires switch.weights.")
    else:
        raise ValueError(f"Unsupported switch discipline {kind!r}.")

    def classify(packet: Packet) -> int:
        # Days uses the sorted flow number modulo the number of classes.
        assert isinstance(packet.flow_id, int)
        return packet.flow_id % len(values)

    return SERVERS[kind](
        env, rate, values, flow_classes=classify, origin=origin, waiting_limit=capacity,
    )


def simulate(scenario: Table, output: Path) -> Counts:
    """Build a custom graph from the input alone, including all idle ports."""
    switch = scenario["switch"]
    if "topology" in scenario or "edges" not in scenario:
        raise ValueError("Only custom graphs with edges and hosts are supported.")
    if scenario.get("routing", {}).get("policy", "ShortestPath") != "ShortestPath":
        raise ValueError("Only ShortestPath routing is supported.")
    if scenario.get("link", {}).get("mode", "None") != "None":
        raise ValueError("PFC and credits are not supported.")
    if switch["drop"] != "TailDrop":
        raise ValueError("Only TailDrop is supported.")
    if "ecn" in switch or "ecn_by_rate" in switch:
        raise ValueError("ECN is not supported.")
    if {"flow_set", "collective", "collective_set", "compute"} & scenario.keys():
        raise ValueError("Only explicit flows are supported.")
    flows = sorted(map(flow_key, scenario.get("flow", [])))

    env = simpy.Environment()
    rec = Recorder(env)
    graph = nx.Graph()
    graph.add_edges_from(scenario["edges"])
    cables = links(scenario)
    ids = {edge: i for i, edge in enumerate(cables)}
    hosts: dict[int, Host] = {}
    devices: list[Host | Port | Scheduler] = []
    wires: list[Wire] = []
    departures: list[dict[int, Tap]] = [{} for _ in cables]
    arrivals: list[dict[int, Tap]] = [{} for _ in cables]

    # Each host and egress port owns one directed link. With these custom
    # graphs the sorted process IDs therefore coincide with the link IDs.
    for i, ((source, _), (rate, delay)) in enumerate(cables.items()):
        origin = Origin(i)
        kind, number = source
        if kind == "host":
            device = Host(env, rate, origin=origin, process_count=len(cables))
            hosts[number] = device
        else:
            device = switch_port(env, switch, rate, origin)
        wire = Wire(env, lambda ns=delay: seconds(ns), wire_id=i, origin=origin)
        device.out = FIBDemux(ends=departures[i])
        wire.out = FIBDemux(ends=arrivals[i])
        devices.append(device)
        wires.append(wire)

    # Days includes events at duration. SimPy's stopping horizon is exclusive.
    horizon = to_ns(scenario.get("duration", 1500)) + 1
    warned = False
    for fid, flow in enumerate(flows):
        path = [("host", flow.source)]
        switches = shortest_path(graph, flow.source, flow.target)
        if not warned and len(switches) > 2:
            # A tied route must branch somewhere on the chosen path.
            choices = nx.predecessor(graph, flow.target)
            if any(len(choices[s]) > 1 for s in switches):
                print(
                    f"Flow {fid} has several shortest paths. "
                    "Days and ns.py may differ in their choice of route."
                )
                warned = True
        path.extend(("switch", s) for s in switches)
        path.append(("host", flow.target))
        route = [ids[edge] for edge in pairwise(path)]
        destination = hosts[flow.target]
        destination.receivers[fid] = PacketSink(
            env, rec_arrivals=False, rec_waits=False
        )
        # At a switch the next egress owns the arrival. A descriptor's
        # target_lp would send the packet to the reverse port instead.
        for link, target in pairwise([*route, destination.origin.number]):
            departures[link][fid] = rec.departure(
                wires[link], link=link, source=link, target=target
            )
            receiver = devices[target]
            arrivals[link][fid] = rec.arrival(
                receiver, link=link, node=target,
                disposition="delivered" if receiver is destination else None,
            )

        # Every nonempty flow reserves its first ID, even beyond the cutoff.
        finish = max(horizon, flow.start_ns + 1)
        kind, limit = flow.termination
        if kind == "duration":
            finish = min(finish, flow.start_ns + limit)
        sender = hosts[flow.source]
        source = ConstantSource(
            sender, flow.packet_size, seconds(flow.interval_ns),
            initial_delay=seconds(flow.start_ns), finish=seconds(finish),
            size=limit if kind == "bytes" else None, flow_id=fid, dst=flow.target,
        )
        source.out = rec.source(sender.tx, route=route)

    steps = 0
    stop = seconds(horizon)
    while env.peek() < stop:
        env.step()
        steps += 1
    rec.write(output)
    delivered = sum(row[2] == "delivered" for row in rec.arrivals)
    dropped = sum(row[2] == "dropped" for row in rec.arrivals)
    return Counts(steps, len(rec.packets), delivered, dropped)


def describe(name: str, row: bytes | None) -> str:
    """Give both the literal row and enough context to locate the event."""
    if row is None:
        return "<EOF>"
    fields = row.decode("utf-8", errors="replace").rstrip().split(",")
    packet = fields[0]
    if not packet.isdecimal() or len(fields) < 5:
        return repr(row)
    if name == "packets.csv":
        return f"packet={packet} {row!r}"
    time, process = fields[1], fields[3]
    return f"time_ns={time} process={process} packet={packet} {row!r}"


def first_difference(expected: Path, actual: Path) -> str | None:
    """Compare bytes through the first mismatch, including headers and newlines."""
    for name in PACKET_FILES:
        with (expected / name).open("rb") as left, (actual / name).open("rb") as right:
            for number, (a, b) in enumerate(zip_longest(left, right), 1):
                if a != b:
                    return (
                        f"{name} row {number} differs\n"
                        f"Days  {describe(name, a)}\n"
                        f"ns.py {describe(name, b)}"
                    )
    return None


def compare(
    source: Path, output: Path, days: Path | None = None
) -> tuple[Counts, str | None]:
    """Keep the Python output. A fresh Days run lives only for this comparison."""
    folder = output.resolve()
    if folder.is_relative_to(FIXTURES) or folder == source.resolve():
        raise ValueError("Choose a separate output directory outside the references.")
    with TemporaryDirectory() as tmp:
        if source.is_dir():
            reference = source
            data = json.loads(source.with_suffix(".json").read_text(encoding="utf-8"))
            scenario = data["scenario"]
        else:
            if days is None:
                raise ValueError("A TOML scenario requires --days BINARY.")
            scenario = tomllib.loads(source.read_text(encoding="utf-8"))
            reference = Path(tmp) / "days"
            subprocess.run(
                [
                    str(days), str(source), "--engine", "scalar", "--observe", "full",
                    "--output", str(reference), "--quiet",
                ],
                check=True, stdout=subprocess.DEVNULL,
            )
        counts = simulate(scenario, output)
        return counts, first_difference(reference, output)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Reference directory or TOML file")
    parser.add_argument("--days", type=Path, help="Days executable for TOML input")
    parser.add_argument("--output", type=Path, help="Directory for ns.py CSVs")
    args = parser.parse_args(argv)
    output = args.output or Path("build/compare_days") / args.source.stem
    try:
        counts, difference = compare(args.source, output, args.days)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
    print(f"Routes from ns.topos.routing.shortest_path. Wrote ns.py CSVs to {output}.")
    if difference is not None:
        print(difference)
        return 1
    print(f"{', '.join(PACKET_FILES)} equal Days byte for byte.")
    print(
        f"{counts.events} SimPy events, {counts.packets} packets, "
        f"{counts.delivered} delivered, {counts.dropped} dropped."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
