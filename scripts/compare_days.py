"""Compare ns.py packet CSVs with a Days reference or a fresh scalar run."""

import argparse
import json
import subprocess
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal
from enum import IntEnum
from itertools import pairwise, zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple

import networkx as nx
import simpy

from ns.demux.fib_demux import FIBDemux
from ns.flow.cc import TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.dcqcn import DCQCN
from ns.flow.dctcp import DCTCP
from ns.flow.flow import Flow as Stream
from ns.flow.hpcc import DEFAULT_AI_BYTES, HPCC
from ns.flow.swift import Swift
from ns.host.host import Host
from ns.packet.constant import ConstantSource
from ns.packet.dcqcn_source import DCQCNSink, DCQCNSource
from ns.packet.packet import Packet
from ns.packet.roce_generator import RoCEPacketGenerator, SelectiveRoCE
from ns.packet.roce_sink import RoCESink, SelectiveRoCESink, SwiftSink
from ns.packet.sink import PacketSink
from ns.packet.swift import SwiftRoCE
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.port.wire import Wire
from ns.scheduler.base import Scheduler
from ns.scheduler.credit import Credit
from ns.scheduler.ecn import ECNRamp
from ns.scheduler.fifo import FIFOServer
from ns.scheduler.pfc import PFC
from ns.switch.fair import SERVERS
from ns.topos.routing import shortest_path
from ns.utils.recorder import Recorder, Tap
from ns.utils.schedule import Origin, seconds, serialization_ns, to_ns
from scripts.days_reference import FIXTURES, PACKET_FILES

type Table = dict[str, Any]
type Endpoint = tuple[str, int]
type Cable = tuple[Endpoint, Endpoint]


class Transport(IntEnum):
    """Order of transports in the Days traffic key."""

    CONSTANT = 0
    RENO = 1
    CUBIC = 2
    DCTCP = 3
    DCQCN = 4
    ROCE = 5


@dataclass(frozen=True, order=True)
class DCQCNKey:
    """Order by the initial controller settings, including the rounded gain."""

    settings: tuple[int, ...]
    cnp_interval_ns: int
    pacing_interval_ns: int
    feedback_priority: int
    cc: DCQCN = field(compare=False)


class HPCCKey(NamedTuple):
    """Sort absent rates as zero. Resolve them only after assigning flow IDs."""

    base_rtt_ns: int
    ai_bytes: int = DEFAULT_AI_BYTES
    min_rate_bps: int = 0
    max_rate_bps: int = 0
    int_bytes_per_hop: int = 0
    target_ppm: int = 950_000
    max_stage: int = 5

    def controller(self, host_rate: float) -> HPCC:
        return HPCC(
            self.base_rtt_ns,
            self.max_rate_bps or host_rate,
            min_rate=self.min_rate_bps or None,
            ai_bytes=self.ai_bytes,
            int_bytes_per_hop=self.int_bytes_per_hop,
            target_ppm=self.target_ppm,
            max_stage=self.max_stage,
        )


@dataclass(frozen=True, order=True)
class SwiftKey:
    """The Swift settings of a flow, in the order in which Days compares them.

    Flows are sorted by their settings to number them as Days does. Days sorts
    the receive pools between the window limits and the gains, so the fields of
    this dataclass follow that order.
    """

    # Base target and hop delay and flow scaling (ns), then the smallest, largest
    # and initial window (Q16 packets).
    targets_and_windows: tuple[int, ...]

    # The receiver: frames and payload bytes in its buffer, and its read rate.
    rx_packets: int
    rx_bytes: int
    rx_service_bps: int

    # ai, beta, max_cut and ema_alpha (all Q16), then the target NIC level.
    gains_and_target: tuple[int, ...]

    # The controller built from these settings. It takes no part in comparisons.
    cc: Swift = field(compare=False)


class RoCEControl(IntEnum):
    """Order of the variants of Days' RoceControlKey."""

    DCQCN = 0
    NONE = 1
    SWIFT = 2
    HPCC = 3


class RoCE(NamedTuple):
    """Days' RoceTrafficKey order. A zero reorder window sorts Go-back-N first."""

    control: RoCEControl
    hpcc: HPCCKey | None
    swift: SwiftKey | None
    feedback_priority: int
    retransmit_timeout_ns: int
    ack_every_packets: int = 1
    nack_interval_ns: int = 500_000
    duplicate_ack: bool = True
    ack_size_bytes: int = 64
    window_bytes: int = 0
    variable_window: bool = False
    reorder_packets: int = 0
    retry_limit: int = 0


class Flow(NamedTuple):
    """Days' explicit flow key, in sort order (src/scenario/compile.rs)."""

    source: int
    target: int
    priority: int
    start_ns: int
    interval_ns: int
    packet_size: int
    termination: tuple[str, int]
    transport: Transport
    dcqcn: DCQCNKey | None = None
    roce: RoCE | None = None


class Counts(NamedTuple):
    events: int
    packets: int
    delivered: int
    dropped: int


def constant(dist: Table) -> float:
    if dist.get("low") is None or dist["low"] != dist.get("high"):
        raise ValueError("Only constant packet sizes and intervals are supported.")
    return dist["low"]


def dcqcn_key(
    options: Table,
    priority: int,
    mtu: int,
    pair: RoCE | None,
) -> DCQCNKey:
    """Convert Days' decimal Gbit/s to whole bit/s before sorting flows."""
    if "max_rate_gbps" not in options:
        raise ValueError("DCQCN needs max_rate_gbps in [flow.traffic.dcqcn].")
    rates = {
        "max_rate_gbps",
        "min_rate_gbps",
        "rate_gbps",
        "ai_rate_gbps",
        "hai_rate_gbps",
    }
    timers = {"alpha_resume_interval_ns", "rate_decrease_interval_ns", "rp_timer_ns"}
    plain = {"cnp_priority", "cnp_interval_ns", "pacing_interval_ns"}
    if pair is not None and (bad := plain & options.keys()):
        raise ValueError(f"RoCE does not use {min(bad)}.")
    settings: Table = {}
    for name, value in options.items():
        if name in rates or name in timers or name in plain:
            amount = Decimal(str(value))
            if name in rates:
                amount *= 1_000_000_000
            if amount < 0 or amount != int(amount):
                raise ValueError(f"{name} must give a nonnegative whole value.")
            settings[name.removesuffix("_gbps")] = int(amount)
        elif name in ("g", "fast_recovery_times", "clamp_target_rate"):
            settings[name] = value
        else:
            raise ValueError(f"Unknown DCQCN option {name!r}.")
    feedback = settings.pop("cnp_priority", priority)
    if feedback > 7:
        raise ValueError("cnp_priority must be between 0 and 7.")
    cnp = settings.pop("cnp_interval_ns", 0)
    pacing = settings.pop("pacing_interval_ns", 1000)
    if not pacing:
        raise ValueError("pacing_interval_ns must be positive.")
    cc = DCQCN(**settings)
    if settings.get("min_rate", 100_000_000) > cc.rate:
        raise ValueError("DCQCN minimum rate exceeds the initial rate.")
    if pair is not None:
        feedback = pair.feedback_priority
        pacing = serialization_ns(mtu, cc.max_rate)
    key = (
        cc.rate,
        cc.min_rate,
        cc.max_rate,
        cc.ai_rate,
        cc.hai_rate,
        cc.g_q63,
        cc.alpha_resume_interval_ns,
        cc.rate_decrease_interval_ns,
        cc.rp_timer_ns,
        cc.fast_recovery_times,
        cc.clamp_target_rate,
    )
    return DCQCNKey(key, cnp, pacing, feedback, cc)


def swift_key(options: Table, mtu: int) -> SwiftKey:
    """Read a [flow.traffic.swift] table and build the controller of one flow.

    Keep decimal gains until the controller rounds them to Q16.16 (integers that
    count units of 1 / 65536). `mtu` is the payload of a frame in bytes.
    """

    # The receiver counts slots and bytes separately. Convert Gbit/s to
    # whole bit/s before using the drain rate to order flows.
    config = options.copy()
    packets = config.pop("rx_packets", 64)
    capacity = config.pop("rx_bytes", packets * mtu)
    rate = Decimal(str(config.pop("rx_service_gbps", 100))) * 1_000_000_000
    if rate <= 0 or rate != int(rate):
        raise ValueError("Swift rx_service_gbps must give a positive whole number of bits/s.")

    # Times must be whole ns, even if the input uses decimal notation.
    times = {"base_target_ns", "hop_ns", "flow_scale_ns"}
    windows = {"initial_cwnd_packets", "min_cwnd_packets", "max_cwnd_packets"}
    gains = {"ai", "beta", "max_cut", "ema_alpha", "rx_target"}
    if unknown := config.keys() - times - windows - gains:
        raise ValueError(f"Unknown Swift option {min(unknown)!r}.")
    for name in times & config.keys():
        if config[name] != int(config[name]):
            raise ValueError(f"Swift {name} must give whole nanoseconds.")
        config[name] = int(config[name])

    # `Swift` names the windows without the "_packets" suffix.
    for name in windows & config.keys():
        config[name.removesuffix("_packets")] = config.pop(name)

    # Sort the same rounded values that the controller will use. Comparing
    # the input decimals can assign different flow IDs on a tie. Options that
    # are left out take the defaults of `Swift`.
    cc = Swift(**config)
    return SwiftKey(
        (
            cc.base_target_ns,
            cc.hop_ns,
            config.get("flow_scale_ns", 0),
            cc.min_cwnd_q16,
            cc.max_cwnd_q16,
            cc.fcwnd_q16,
        ),
        packets,
        capacity,
        int(rate),
        (cc.ai_q16, cc.beta_q16, cc.max_cut_q16, cc.ema_q16, cc.rx_target),
        cc,
    )


def roce_key(traffic: Table, priority: int, mtu: int) -> RoCE:
    """DCQCN is the default. A controller-free pair uses the host line rate."""
    options = traffic.get("roce", {}).copy()
    if "retransmit_timeout_ns" not in options:
        raise ValueError("RoCE needs retransmit_timeout_ns, or 0 for no timer.")
    control = options.pop("congestion_control", "dcqcn")
    if control not in ("dcqcn", "none", "hpcc", "swift"):
        raise ValueError('Choose RoCE congestion_control = "dcqcn", "none", "hpcc" or "swift".')
    if control == "dcqcn" and "dcqcn" not in traffic:
        raise ValueError("DCQCN requires a [flow.traffic.dcqcn] table.")
    if control == "none" and "dcqcn" in traffic:
        raise ValueError("Fixed-rate RoCE takes no DCQCN table.")

    recovery = options.pop("recovery", "go_back_n")
    hpcc = swift = None
    if control == "swift":
        if "dcqcn" in traffic or "hpcc" in traffic:
            raise ValueError("Swift takes no dcqcn or hpcc table.")
        if "window_bytes" in options or options.get("variable_window"):
            raise ValueError("Swift sets its own window.")
        if recovery != "go_back_n":
            raise ValueError("Swift requires Go-back-N recovery.")
        if options.get("ack_every_packets", 1) != 1:
            raise ValueError("Swift requires ack_every_packets = 1 in Days.")
        if "swift" not in traffic:
            raise ValueError("Swift needs a [flow.traffic.swift] table.")
        swift = swift_key(traffic["swift"], mtu)
    elif "swift" in traffic:
        raise ValueError('The swift table requires congestion_control = "swift".')

    if control == "hpcc":
        if "dcqcn" in traffic:
            raise ValueError("HPCC takes no [flow.traffic.dcqcn] table.")
        if {"window_bytes", "variable_window"} & options.keys():
            raise ValueError("HPCC sets its own window.")
        if recovery != "go_back_n":
            raise ValueError("HPCC requires Go-back-N recovery.")
        config = traffic.get("hpcc", {})
        if "base_rtt_ns" not in config:
            raise ValueError("HPCC needs base_rtt_ns in [flow.traffic.hpcc].")
        if unknown := config.keys() - HPCCKey._fields:
            raise ValueError(f"Unknown HPCC option {min(unknown)!r}.")
        for name in ("min_rate_bps", "max_rate_bps"):
            if config.get(name, 1) <= 0:
                raise ValueError(f"HPCC {name} must be positive.")
        hpcc = HPCCKey(**config)
    elif "hpcc" in traffic:
        raise ValueError('The hpcc table requires congestion_control = "hpcc".')

    if recovery == "selective":
        for name in ("retransmit_timeout_ns", "reorder_packets", "retry_limit"):
            if type(options.get(name)) is not int or options[name] <= 0:
                raise ValueError(f"Selective recovery needs a positive integer {name}.")
        if options.get("ack_every_packets", 1) != 1:
            raise ValueError("Selective recovery requires ack_every_packets = 1.")
        if not options.get("duplicate_ack", True):
            raise ValueError("Selective recovery requires duplicate_ack = true.")
        if options.get("ack_size_bytes", 64) < 32:
            raise ValueError("Selective recovery requires ack_size_bytes >= 32.")
    elif recovery == "go_back_n":
        if {"reorder_packets", "retry_limit"} & options.keys():
            raise ValueError("reorder_packets and retry_limit need selective recovery.")
    else:
        raise ValueError('Choose RoCE recovery = "go_back_n" or "selective".')
    feedback = options.pop("feedback_priority", priority)
    if not 0 <= feedback <= 7:
        raise ValueError("feedback_priority must be between 0 and 7.")
    if unknown := options.keys() - RoCE._fields[4:]:
        raise ValueError(f"Unknown RoCE option {min(unknown)!r}.")
    return RoCE(RoCEControl[control.upper()], hpcc, swift, feedback, **options)


def flow_key(flow: Table) -> Flow:
    ((src, dst),) = flow["graph"]
    traffic = flow["traffic"]
    priority = flow.get("priority", 0)
    kind = flow["flow_type"]
    packet_size = int(constant(traffic["pkt_size_dist"]))
    roce = dcqcn = None
    if kind != "PacketDistribution" and ("duration" in traffic or traffic.get("size", 0) <= 0):
        raise ValueError(f"{kind} requires a positive byte size.")
    if "dcqcn" in traffic and kind not in ("RoCE", "DCQCN"):
        raise ValueError("DCQCN options require a DCQCN or RoCE flow.")
    if "hpcc" in traffic and kind != "RoCE":
        raise ValueError("HPCC options require a RoCE flow.")
    if "swift" in traffic and kind != "RoCE":
        raise ValueError("Swift options require a RoCE flow.")
    if "size" in traffic:
        bound = ("bytes", traffic["size"])
    else:
        bound = ("duration", to_ns(traffic["duration"]))
    if kind in ("RoCE", "DCQCN"):
        if not 0 <= priority <= 7:
            raise ValueError(f"{kind} priority must be between 0 and 7.")
        if "tcp" in traffic:
            raise ValueError(f"Unsupported controller table on {kind} traffic.")
        if kind == "RoCE":
            roce = roce_key(traffic, priority, packet_size)
        elif "roce" in traffic:
            raise ValueError("DCQCN flows take no RoCE options.")
        if kind == "DCQCN" or "dcqcn" in traffic:
            dcqcn = dcqcn_key(traffic.get("dcqcn", {}), priority, packet_size, roce)
        interval = dcqcn.pacing_interval_ns if dcqcn else 0
        transport = Transport.ROCE if roce else Transport.DCQCN
    elif kind == "PacketDistribution":
        interval = to_ns(constant(traffic["arr_dist"]))
        transport = Transport.CONSTANT
    elif kind == "TCP":
        # ACKs clock TCP. Days ignores arr_dist even when ordering the flows.
        interval = 0
        name = traffic["tcp"]["cc_algorithm"].removeprefix("TCP").upper()
        if name not in ("RENO", "CUBIC", "DCTCP"):
            raise ValueError(f"Unsupported TCP congestion control {name!r}.")
        transport = Transport[name]
    else:
        raise ValueError(f"Unsupported flow type {kind!r}.")
    return Flow(
        src,
        dst,
        priority,
        to_ns(traffic.get("initial_delay", 0)),
        interval,
        packet_size,
        bound,
        transport,
        dcqcn,
        roce,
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
            row.get("rate_bps", rate),
            row.get("propagation_ns", delay),
        )
    cables.update({(b, a): settings for (a, b), settings in cables.items()})
    return dict(sorted(cables.items()))


def marking(switch: Table, seed: int, rate: int) -> ECNRamp | None:
    """Use the common ECN ramp or the entry for this egress rate."""
    ramp = switch.get("ecn")
    if "ecn_by_rate" in switch:
        ramp = {row["rate_bps"]: row for row in switch["ecn_by_rate"]}[rate]
    if ramp is None:
        return None
    return ECNRamp(
        ramp["kmin_bytes"],
        ramp["kmax_bytes"],
        ramp["pmax"],
        switch["ecn_capacity_bytes"],
        seed,
    )


def pause_policy(policy: Table, flows: list[Flow], delays: list[float]) -> PFC:
    """The priority comes from the flow, independently of its scheduling class."""

    def priority(packet: Packet) -> int:
        assert isinstance(packet.flow_id, int)
        flow = flows[packet.flow_id]
        feedback = flow.roce or flow.dcqcn
        if feedback is not None and packet.is_roce_control:
            return feedback.feedback_priority
        return flow.priority

    xoff = list(policy["xoff"])
    for i, quanta in enumerate(policy.get("pause_quanta", [])):
        if quanta == 0:
            xoff[i] = 0
    return PFC(
        xoff,
        policy["xon"],
        policy["buffer_capacity"],
        reverse_delay=lambda upstream: delays[upstream.origin.number],
        priority=priority,
        host_links=policy.get("host_links", False),
    )


def switch_port(
    env: simpy.Environment,
    switch: Table,
    rate: int,
    origin: Origin,
    *,
    ecn: ECNRamp | None = None,
    pfc: PFC | None = None,
    credit: Credit | None = None,
    credited_inputs: bool = False,
    telemetry: bool = False,
) -> Port | Scheduler:
    """Build one egress using the scenario's waiting capacity and class table."""
    kind = switch["discipline"]
    capacity = switch["capacity"]
    if kind == "FIFO":
        if not (ecn or pfc or credit or credited_inputs or telemetry):
            return Port(env, rate, origin=origin, waiting_limit=capacity)
        return FIFOServer(
            env,
            rate,
            origin=origin,
            waiting_limit=capacity,
            ecn=ecn,
            pfc=pfc,
            credit=credit,
            telemetry=telemetry,
        )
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
        env,
        rate,
        values,
        flow_classes=classify,
        origin=origin,
        waiting_limit=capacity,
        ecn=ecn,
        pfc=pfc,
        credit=credit,
        telemetry=telemetry,
    )


def simulate(scenario: Table, output: Path) -> Counts:
    """Build a custom graph from the input alone, including all idle ports."""
    switch = scenario["switch"]
    if "topology" in scenario or "edges" not in scenario:
        raise ValueError("Only custom graphs with edges and hosts are supported.")
    if scenario.get("routing", {}).get("policy", "ShortestPath") != "ShortestPath":
        raise ValueError("Only ShortestPath routing is supported.")
    settings = scenario.get("link", {})
    mode = settings.get("mode", "None")
    if mode not in ("None", "Pfc", "Credit"):
        raise ValueError(f"Unsupported link mode {mode!r}.")
    if switch["drop"] != "TailDrop":
        raise ValueError("Only TailDrop is supported.")
    if {"flow_set", "collective", "collective_set", "compute"} & scenario.keys():
        raise ValueError("Only explicit flows are supported.")
    flows = sorted(map(flow_key, scenario.get("flow", [])))
    telemetry = any(f.roce and f.roce.hpcc for f in flows)
    if telemetry and any(f.roce and f.roce.reorder_packets for f in flows):
        raise ValueError("Days cannot combine HPCC with selective RoCE.")
    if telemetry and any(f.roce and f.roce.swift for f in flows):
        raise ValueError("Days cannot combine HPCC with Swift.")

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
    pfc = None
    if mode == "Pfc":
        delays = [seconds(delay) for _, delay in cables.values()]
        pfc = pause_policy(settings["pfc"], flows, delays)

    # Each host and egress port owns one directed link. With these custom
    # graphs the sorted process IDs therefore coincide with the link IDs.
    for i, ((source, target), (rate, delay)) in enumerate(cables.items()):
        origin = Origin(i)
        # Only links into a switch spend credit. Host-facing switch ports
        # still return units to their inputs when they start service.
        credit = None
        if mode == "Credit" and target[0] == "switch":
            credit = Credit(**settings["credit"], reverse_delay=seconds(delay))
        kind, number = source
        if kind == "host":
            device = Host(
                env,
                rate,
                origin=origin,
                process_count=len(cables),
                pfc=pfc,
                credit=credit,
            )
            hosts[number] = device
        else:
            device = switch_port(
                env,
                switch,
                rate,
                origin,
                ecn=marking(switch, scenario.get("seed", 0), rate),
                pfc=pfc,
                credit=credit,
                credited_inputs=mode == "Credit",
                telemetry=telemetry,
            )
        wire = Wire(env, lambda ns=delay: seconds(ns), wire_id=i, origin=origin)
        device.out = FIBDemux(ends=departures[i])
        wire.out = FIBDemux(ends=arrivals[i])
        devices.append(device)
        wires.append(wire)

    def connect(fid: int, path: list[Endpoint], *, feedback: bool = False) -> list[int]:
        """Wire one path and tap both sides of each link."""
        route = [ids[edge] for edge in pairwise(path)]
        destination = hosts[path[-1][1]]
        disposition = "feedback" if feedback else "delivered"
        # At a switch the next egress owns the arrival. A descriptor's
        # target_lp would send the packet to the reverse port instead.
        for link, target in pairwise([*route, destination.origin.number]):
            departures[link][fid] = rec.departure(
                wires[link], link=link, source=link, target=target
            )
            receiver = devices[target]
            arrivals[link][fid] = rec.arrival(
                receiver,
                link=link,
                node=target,
                disposition=disposition if receiver is destination else None,
            )
        return route

    # Days includes events at duration. SimPy's stopping horizon is exclusive.
    horizon = to_ns(scenario.get("duration", 1500)) + 1
    for fid, flow in enumerate(flows):
        path: list[Endpoint] = [("host", flow.source)]
        switches = shortest_path(graph, flow.source, flow.target)
        path.extend(("switch", s) for s in switches)
        path.append(("host", flow.target))
        route = connect(fid, path)
        sender, destination = hosts[flow.source], hosts[flow.target]
        kind, limit = flow.termination
        if flow.transport != Transport.CONSTANT:
            reverse = connect(fid, path[::-1], feedback=True)
            stream = Stream(
                fid,
                flow.source,
                flow.target,
                size=limit,
                start_time=seconds(flow.start_ns),
            )
            control = flow.dcqcn
            if flow.roce is not None:
                pair = flow.roce
                rto = seconds(pair.retransmit_timeout_ns)
                if pair.swift:
                    swift = pair.swift
                    stream.path = path  # Count every forward link in the delay target.
                    receiver = SwiftSink(
                        env,
                        host=destination,
                        size=limit,
                        rx_packets=swift.rx_packets,
                        rx_bytes=swift.rx_bytes,
                        rx_service_rate=swift.rx_service_bps,
                        ack_every_packets=pair.ack_every_packets,
                        nack_interval=seconds(pair.nack_interval_ns),
                        duplicate_ack=pair.duplicate_ack,
                        ack_size=pair.ack_size_bytes,
                        rec_arrivals=False,
                        rec_waits=False,
                    )
                    roce = SwiftRoCE(
                        env,
                        stream,
                        host=sender,
                        mtu=flow.packet_size,
                        sink=receiver,
                        rto=rto,
                        priority=flow.priority,
                        cc=swift.cc,
                    )
                elif pair.reorder_packets:
                    receiver = SelectiveRoCESink(
                        env,
                        host=destination,
                        size=limit,
                        mtu=flow.packet_size,
                        reorder_packets=pair.reorder_packets,
                        ack_size=pair.ack_size_bytes,
                        rec_arrivals=False,
                        rec_waits=False,
                    )
                    roce = SelectiveRoCE(
                        env,
                        stream,
                        host=sender,
                        sink=receiver,
                        rto=rto,
                        retry_limit=pair.retry_limit,
                        window=pair.window_bytes,
                        priority=flow.priority,
                        variable_window=pair.variable_window,
                        cc=control.cc if control else None,
                    )
                else:
                    receiver = RoCESink(
                        env,
                        host=destination,
                        size=limit,
                        ack_every_packets=pair.ack_every_packets,
                        nack_interval=seconds(pair.nack_interval_ns),
                        duplicate_ack=pair.duplicate_ack,
                        ack_size=pair.ack_size_bytes,
                        rec_arrivals=False,
                        rec_waits=False,
                    )
                    controller = control.cc if control else None
                    if pair.hpcc:
                        stream.path = path
                        controller = pair.hpcc.controller(sender.rate)
                    roce = RoCEPacketGenerator(
                        env,
                        stream,
                        host=sender,
                        mtu=flow.packet_size,
                        sink=receiver,
                        rto=rto,
                        window=pair.window_bytes,
                        priority=flow.priority,
                        variable_window=pair.variable_window,
                        cc=controller,
                    )
                roce.on_frame = rec.source(route=route).put
                receiver.out = rec.source(destination.tx, route=reverse)
                continue
            if control is not None:
                stream.finish_time = seconds(horizon)
                notification = DCQCNSink(
                    env,
                    host=destination,
                    cnp_interval=seconds(control.cnp_interval_ns),
                    rec_arrivals=False,
                    rec_waits=False,
                )
                paced = DCQCNSource(
                    env,
                    stream,
                    control.cc,
                    host=sender,
                    mtu=flow.packet_size,
                    pacing_interval=seconds(flow.interval_ns),
                    sink=notification,
                )
                paced.out = rec.source(sender.tx, route=route)
                notification.out = rec.source(destination.tx, route=reverse)
                continue
            mss = flow.packet_size
            if flow.transport == Transport.CUBIC:
                cc = TCPCubic(mss=mss, cwnd=mss)
            elif flow.transport == Transport.DCTCP:
                cc = DCTCP(mss=mss)
            else:
                cc = TCPReno(mss=mss, cwnd=2 * mss)
            tcp = TCPPacketGenerator(env, stream, cc, host=sender)
            sink = TCPSink(env, rec_arrivals=False, rec_waits=False, host=destination)
            destination.receivers[fid] = sink
            tcp.out = rec.source(sender.tx, route=route, kind="tcp_data")
            sink.out = rec.source(destination.tx, route=reverse, kind="tcp_ack")
            continue

        destination.receivers[fid] = PacketSink(env, rec_arrivals=False, rec_waits=False)
        finish = horizon
        if kind == "duration":
            finish = min(finish, flow.start_ns + limit)
        source = ConstantSource(
            sender,
            flow.packet_size,
            seconds(flow.interval_ns),
            initial_delay=seconds(flow.start_ns),
            finish=seconds(finish),
            # A flow that lasts zero seconds is empty, so it takes no packet ID.
            size=limit if kind == "bytes" or limit == 0 else None,
            flow_id=fid,
            dst=flow.target,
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


def compare(source: Path, output: Path, days: Path | None = None) -> tuple[Counts, str | None]:
    """Keep the Python output. A fresh Days run lives only for this comparison."""
    folder = output.resolve()
    if folder.is_relative_to(FIXTURES) or folder == source.resolve():
        raise ValueError("Choose a separate output directory outside the references.")
    with TemporaryDirectory() as tmp:
        if source.is_dir():
            reference = source
            data = json.loads(
                source.with_suffix(".json").read_text(encoding="utf-8"),
                parse_float=Decimal,
            )
            scenario = data["scenario"]
        else:
            if days is None:
                raise ValueError("A TOML scenario requires --days BINARY.")
            # The Q63 gain uses more significant digits than a binary float.
            scenario = tomllib.loads(
                source.read_text(encoding="utf-8"),
                parse_float=Decimal,
            )
            reference = Path(tmp) / "days"
            subprocess.run(
                [
                    str(days),
                    str(source),
                    "--engine",
                    "scalar",
                    "--observe",
                    "full",
                    "--output",
                    str(reference),
                    "--quiet",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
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
