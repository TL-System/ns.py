"""The recorded packets of each scenario must come out again, byte for byte."""

import json
import tomllib
from collections.abc import Hashable
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest

from ns.scheduler.base import Scheduler
from ns.topos import rail
from ns.topos.routing import all_shortest_paths, fat_tree_ecmp
from ns.utils.schedule import to_ns
from ns.utils.splitmix import mix
from scripts.compare_days import first_difference
from tests.exact.random_collective import exchanges, position, stage_hash
from tests.reference.scenarios.replay import (
    FOLDER,
    NAMES,
    HashedNetwork,
    flow_seeds,
    load,
    simulate,
)


@pytest.mark.parametrize("name", NAMES)
def test_the_recorded_packets_come_out_again(name: str, tmp_path: Path) -> None:
    simulate(load(name), tmp_path, flow_seeds(name))
    assert first_difference(FOLDER / name, tmp_path) is None


def test_adaptive_pfc_sends_only_the_first_pause_and_last_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The packet files alone cannot distinguish two overlapping holds from one.
    pauses, resumes = [], []
    pause, resume = Scheduler.pause, Scheduler.resume

    def stop(port: Scheduler, cls: Hashable) -> None:
        pauses.append(to_ns(port.env.now))
        pause(port, cls)

    def wake(port: Scheduler, cls: Hashable) -> None:
        resumes.append(to_ns(port.env.now))
        resume(port, cls)

    monkeypatch.setattr(Scheduler, "pause", stop)
    monkeypatch.setattr(Scheduler, "resume", wake)
    simulate(load("adaptive_pfc"), tmp_path)
    assert pauses == [5166, 5167, 5246, 5247, 6666, 6667, 9332, 9333]
    assert resumes == [5166, 5167, 8166, 8167, 8672, 8673, 11166, 11167]


def test_a_paused_arrival_does_not_wake_its_output(tmp_path: Path) -> None:
    config = load("adaptive_pfc")
    config["seed"] = 1991169742
    config["link"]["pfc"]["host_links"] = True
    config["topology"]["spectrum_x"]["link_delay_ns"] = 215
    config["flow"] = [deepcopy(config["flow"][0]) for _ in range(8)]
    for i, flow in enumerate(config["flow"]):
        flow["priority"] = i % 2
        flow["graph"] = [[i, 8 if i == 3 else 9]]
    trace = simulate(config, tmp_path)
    # At 3215 ns packet 60 reaches paused link 25. Packet 61 wakes link 24
    # before packet 65 of the open priority wakes link 25. Both end at 3295.
    assert [(uid, link) for uid, t, link, _, _ in trace.rec.departures if t == 3295] == [
        (61, 24),
        (65, 25),
    ]


def test_selective_roce_uses_its_dcqcn_pacing_rate(tmp_path: Path) -> None:
    config = load("adaptive_pfc")
    config["flow"] = config["flow"][:1]
    traffic = config["flow"][0]["traffic"]
    traffic["roce"]["congestion_control"] = "dcqcn"
    traffic["dcqcn"] = {"max_rate_gbps": 4}
    trace = simulate(config, tmp_path)
    # The 8 Gb/s card takes 1 µs to send each packet, but starts one only every 2 µs.
    assert [t for _, t, link, _, _ in trace.rec.departures if link == 0] == [
        1000,
        3000,
        5000,
        7000,
        9000,
    ]


# One flow of two hosts at a switch. A packet of 1,000 bytes takes 1,000 ns, and the run ends sooner.
SHORT = """
seed = 7
duration = 0.0000005
edges = [[0, 2], [1, 2]]
hosts = [0, 1]
[link]
propagation_ns = 100
[switch]
port_rate = 8_000_000_000
discipline = "FIFO"
drop = "TailDrop"
capacity = 20
[[flow]]
graph = [[0, 1]]
[flow.traffic]
initial_delay = 0.0
size = 4000
arr_dist = { type = "Uniform", low = 0.000001, high = 0.000001 }
pkt_size_dist = { type = "DiscreteUniform", low = 1000, high = 1000 }
"""
TCP = '[flow.traffic.tcp]\ncc_algorithm = "TCPReno"'
ROCE = '[flow.traffic.roce]\nretransmit_timeout_ns = 100000\ncongestion_control = "none"'


@pytest.mark.parametrize(
    ("kind", "table", "packets"),
    [
        # The host is sending packet 0, and packet 8 waits behind it.
        ("TCP", TCP, ["0,0,tcp_data,1000,0;3;7;4,0,0", "8,0,tcp_data,1000,0;3;7;4,0,0"]),
        # The card builds a RoCE frame only when it starts to send it.
        ("RoCE", ROCE, ["8,0,roce_data,1000,0;3;7;4,0,0"]),
    ],
    ids=["TCP", "RoCE"],
)
def test_a_packet_that_never_leaves_its_host_is_listed(
    kind: str, table: str, packets: list[str], tmp_path: Path
) -> None:
    """The rows of `packets.csv` are those that Days writes for this scenario."""
    text = SHORT.replace("[[flow]]", f'[[flow]]\nflow_type = "{kind}"') + table
    simulate(tomllib.loads(text, parse_float=Decimal), tmp_path)
    assert (tmp_path / "departures.csv").read_text().splitlines()[1:] == []
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == packets


def test_a_dropped_sprayed_reply_keeps_its_whole_route(tmp_path: Path) -> None:
    """A high queue that fits just one trimmed packet drops a NACK at the first switch."""
    config = load("trim_spray")
    config["switch"]["trim"]["trimmed_capacity_bytes"] = 80
    trace = simulate(config, tmp_path, flow_seeds("trim_spray"))
    dropped = [trace.rec.packets[row[0]] for row in trace.arrivals if row[2] == "dropped"]
    assert any(p.kind == "roce_selective_nack" and p.hop == 1 for p in dropped)
    # Each path in this rail fabric has four links, however far the packet got.
    assert all(len(p.route) == 4 for p in dropped)


@pytest.mark.parametrize("name", ["ecmp_rail", "ring_allreduce"])
def test_the_recorder_agrees_with_a_reference_of_days(name: str, tmp_path: Path) -> None:
    """Without a new protocol, the same code writes the records of Days."""
    days = FOLDER.parent / "days"
    text = (days / f"{name}.json").read_text(encoding="utf-8")
    simulate(json.loads(text, parse_float=Decimal)["scenario"], tmp_path)
    assert first_difference(days / name, tmp_path) is None


def test_the_hash_of_a_clear_to_send_and_a_chunk(tmp_path: Path) -> None:
    """Days mixes these numbers for the phases 6 and 7, with the connection as the rank."""
    config = load("cts_fat_tree")
    ring = exchanges(load("cts_fat_tree"), [])[1]

    def value(phase: int, connection: int, chunk: int) -> int:
        start = 7 ^ int.from_bytes(b"ECMP_HAS") ^ 0x6A09E667F3BCC909
        stage = [int.from_bytes(b"COLLECTI"), 4, 0, phase, connection, chunk]
        traffic = [0, 0, 1000, int.from_bytes(b"BYTES\0\0\0"), 24_000]
        return mix(start, *stage, *traffic, int.from_bytes(b"TPC_RENO"))

    # The ring has 4 connections with 12 chunks each, and its numbers follow the 108 of the tree.
    net = simulate(config, tmp_path).net
    assert isinstance(net, HashedNetwork)
    names = [name for name in net.hosts if isinstance(name, int)]
    hosts = [names[h] for h in ring.spec["sources"]]
    for connection in range(4):
        a, b = hosts[connection], hosts[(connection + 1) % 4]
        for chunk in range(12):
            for phase, (src, dst) in ((6, (b, a)), (7, (a, b))):
                number = 108 + 48 * (phase - 6) + 4 * chunk + connection
                paths = all_shortest_paths(net.graph, src, dst)
                assert net.chosen[number] == fat_tree_ecmp(paths, value(phase, connection, chunk))


def test_a_flow_with_a_label_takes_a_source_port_too(tmp_path: Path) -> None:
    """On a rail fabric, the next message from GPU 0 to GPU 9 is the second one of this pair."""
    net = simulate(load("plb_short_queue"), tmp_path).net
    assert isinstance(net, HashedNetwork) and net.router is not None
    fresh = rail.ECMP(net.graph)
    first, second = fresh.routes(0, 9), fresh.routes(0, 9)
    assert first != second
    assert net.router.routes(0, 9) == second


def test_a_message_has_the_hash_of_its_place() -> None:
    ring = exchanges(load("cts_fat_tree"), [])[1]
    m = ring.messages[4]
    assert (m.src, position(ring.spec, m)) == (1, (0, 2))
    assert stage_hash(7, ring, m, (0, 0, 1, 2)) == stage_hash(7, ring, m)


def test_collectives_after_one_group_share_its_timers() -> None:
    """Each host takes one packet ID for the compute, so its first packet has the second ID."""
    rows = (FOLDER / "cts_fat_tree" / "packets.csv").read_text(encoding="utf-8").splitlines()[1:]
    ids = [int(row.split(",")[0]) for row in rows]
    # The IDs of a host go up in steps of 96, the number of hosts and switch ports.
    assert min(ids) == 96
