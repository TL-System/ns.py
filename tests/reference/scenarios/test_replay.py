"""The recorded packets of each scenario must come out again, byte for byte."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from ns.topos import rail
from ns.topos.routing import all_shortest_paths, fat_tree_ecmp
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
