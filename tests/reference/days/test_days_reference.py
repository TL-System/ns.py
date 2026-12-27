"""The checked-in Days observations are usable without a Days or Rust install."""

import csv
import hashlib
import json
import re
from pathlib import Path
from typing import Any

PACKET_CASES = {
    "fifo",
    "ecn_step",
    "ecn_ramp",
    "sp",
    "drr",
    "wrr",
    "wfq",
    "reno",
    "cubic",
    "dctcp",
    "dcqcn",
    "roce_go_back_n",
    "roce_selective",
    "hpcc",
    "shortest_path",
    "swift",
    "pfc",
    "link_credits",
    "ecmp_fat_tree",
    "ecmp_rail",
    "spray_random",
    "spray_permute",
}
COLLECTIVE_CASES = {
    "ring_allreduce",
    "allgather",
    "reduce_scatter",
    "all_to_all",
    "send_recv",
    "double_tree",
    "halving_doubling",
    "hierarchical",
    "nvls",
    "broadcast",
    "seeded_all_to_all",
    "nvlink",
}
HEADERS = {
    "packets.csv": "payload,flow,kind,size_bytes,route,hop,ecn_marked",
    "departures.csv": "payload,time_ns,link,source,target",
    "arrivals.csv": "payload,time_ns,disposition,node,link",
}


def check_exports(directory: Path, fixture: dict[str, Any]) -> None:
    nodes = fixture["logical_processes"]
    links = fixture["links"]
    assert nodes and links
    for i, node in enumerate(nodes):
        assert node["id"] == i and ("host" in node) != ("switch" in node)
        assert links[node["egress_link"]]["source_lp"] == i
    for i, link in enumerate(links):
        assert link["id"] == i and link["rate_bps"] > 0
        assert 0 <= link["source_lp"] < len(nodes)
        assert 0 <= link["target_lp"] < len(nodes)

    assert not (directory / "state.txt").exists()
    tables = {}
    for filename, header in HEADERS.items():
        path = directory / filename
        raw = path.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == fixture["csv_sha256"][filename], path
        lines = raw.decode("utf-8").splitlines()
        assert lines[0] == header, path
        tables[filename] = list(csv.DictReader(lines))
    assert len(tables["packets.csv"]) == fixture["observed"]["sourced_packets"]
    assert len(tables["departures.csv"]) == len(tables["arrivals.csv"])
    for row in tables["departures.csv"]:
        assert links[int(row["link"])]["source_lp"] == int(row["source"])
    for packet in tables["packets.csv"]:
        # Bytes times eight bits per byte and 10^9 ns/s must divide exactly.
        for link_id in packet["route"].split(";"):
            rate = links[int(link_id)]["rate_bps"]
            assert int(packet["size_bytes"]) * 8_000_000_000 % rate == 0


def check_packets(name: str, observed: dict[str, Any], flows: int) -> None:
    assert len(observed["packets"]) == observed["sourced_packets"] > 0
    for packet in observed["packets"]:
        assert packet["size_bytes"] > 0 and 0 <= packet["flow"] < flows
        assert packet["disposition"] in {"delivered", "feedback", "dropped"}
        sent = packet["departures_ns"]
        arrived = packet["arrivals_ns"]
        assert 0 < len(sent) == len(arrived) <= len(packet["route"])
        assert all(0 <= d <= a for d, a in zip(sent, arrived, strict=True))
        if name.startswith("spray_"):
            assert len(packet["switches"]) == len(packet["route"]) - 1
            assert isinstance(packet["path_index"], int)
        if packet["kind"].endswith("_ack"):
            assert packet["acknowledgment"] >= 0
            assert observed["last_ack_ns"][packet["flow"]] >= arrived[-1]

    if name.startswith("ecmp_"):
        assert len(observed["flow_paths"]) == flows
        for pair in observed["flow_paths"]:
            assert pair["forward_switches"] and pair["reverse_switches"]
    if name in {"fifo", "sp", "drr", "wrr", "wfq"}:
        assert len(observed["service"]) == observed["received_packets"]
    if name == "wfq":
        tags = [row["finish_tag"] for row in observed["service"]]
        assert all(re.fullmatch(r"\d+/[1-9]\d*", tag) for tag in tags)
        assert any(not tag.endswith("/1") for tag in tags)
    if name in {"reno", "cubic", "dctcp"}:
        assert observed["tcp"] and all("after_cwnd_bytes" in r for r in observed["tcp"])
    if name in {"hpcc", "swift"}:
        assert len(observed["feedback"]) == observed["received_packets"]
    if name in {"ecn_step", "ecn_ramp", "dctcp", "dcqcn"}:
        assert observed["aqm"]
    if name == "pfc":
        assert observed["pfc"]
    if name == "link_credits":
        assert observed["credit_returns"]
        for grant in observed["credit_returns"]:
            assert grant["credits"] > 0 and grant["sent_ns"] < grant["arrival_ns"]
    if name == "dcqcn":
        assert observed["dcqcn"]
        assert all("after_current_rate_bps" in r for r in observed["dcqcn"])


def test_days_reference_shape() -> None:
    files = {p.stem: p for p in Path(__file__).parent.glob("*.json")}
    assert files.keys() == PACKET_CASES | COLLECTIVE_CASES
    for name, path in sorted(files.items()):
        assert path.stat().st_size < 100_000, name
        fixture = json.loads(path.read_text(encoding="utf-8"))
        assert fixture["protocol"] == name
        assert re.fullmatch("[0-9a-f]{40}", fixture["days_commit"]), name
        assert (fixture["engine"], fixture["observe"]) == ("scalar", "full")
        scenario = fixture["scenario"]
        assert {"seed", "duration", "switch"} <= scenario.keys(), name
        assert "topology" in scenario or {"hosts", "edges"} <= scenario.keys(), name
        observed = fixture["observed"]
        for key in ("received_packets", "received_bytes", "dropped_packets"):
            assert isinstance(observed[key], int) and observed[key] >= 0, name
        check_exports(path.with_suffix(""), fixture)
        if name in PACKET_CASES:
            check_packets(name, observed, len(scenario["flow"]))
        else:
            (collective,) = scenario["collective"]
            assert observed["stages"], name
            for stage in observed["stages"]:
                assert stage["start_ns"] >= 0 and stage["chunk_bytes"] > 0, name
                assert stage["source"] != stage["target"], name
            assert len(observed["completion_ns"]) == collective["flow_count"], name
            if name == "seeded_all_to_all":
                assert len(observed["messages"]) == len(observed["stages"])
