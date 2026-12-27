"""Replay each switch egress independently from Days' scalar CSV files."""

import csv
import json
from pathlib import Path

import pytest
import simpy

from ns.packet.packet import Packet
from ns.scheduler.drr import DRRServer
from ns.scheduler.sp import SPServer
from ns.scheduler.wfq import WFQServer
from ns.scheduler.wrr import WRRServer
from ns.utils.schedule import Origin, call_at, seconds, to_ns


DAYS = Path(__file__).resolve().parents[1] / "reference" / "days"
SERVERS = {"sp": SPServer, "drr": DRRServer, "wrr": WRRServer, "wfq": WFQServer}
FIXTURES = {name: json.loads((DAYS / f"{name}.json").read_text()) for name in SERVERS}


@pytest.mark.parametrize(
    ("name", "node"),
    [
        (name, process["id"])
        for name, fixture in FIXTURES.items()
        for process in fixture["logical_processes"]
        if "switch" in process
    ],
)
def test_switch_port_matches_days(name: str, node: int) -> None:
    fixture = FIXTURES[name]
    switch = fixture["scenario"]["switch"]
    links = fixture["links"]
    link = fixture["logical_processes"][node]["egress_link"]
    packets = {p["payload"]: p for p in fixture["observed"]["packets"]}
    env = simpy.Environment()
    classes = switch["priorities"] if name == "sp" else switch["weights"]

    def classify(packet: Packet) -> int:
        # Days maps flow IDs onto the configured classes by remainder.
        assert isinstance(packet.flow_id, int)
        return packet.flow_id % len(classes)

    server = SERVERS[name](
        env,
        links[link]["rate_bps"],
        classes,
        flow_classes=classify,
        origin=Origin(node),
        waiting_limit=switch["capacity"],
    )
    departures: list[tuple[int, ...]] = []

    class Egress:
        def put(self, packet: Packet) -> None:
            assert env.now == seconds(to_ns(env.now))
            # At a switch the target owns the *next* link on this route.
            route = packets[packet.packet_id]["route"]
            hop = route.index(link) + 1
            target = (
                links[route[hop]]["source_lp"]
                if hop < len(route)
                else links[link]["target_lp"]
            )
            departures.append((packet.packet_id, to_ns(env.now), link, node, target))

    def arrive(row: dict[str, str]) -> None:
        assert env.now == seconds(int(row["time_ns"]))
        payload = int(row["payload"])
        info = packets[payload]
        packet = Packet(env.now, info["size_bytes"], payload, flow_id=info["flow"])
        disposition = "admitted" if server.put(packet) is not None else "dropped"
        assert disposition == row["disposition"], row

    server.out = Egress()
    with (DAYS / name / "arrivals.csv").open() as arrivals:
        for row in csv.DictReader(arrivals):
            if int(row["node"]) == node:
                call_at(env, int(row["time_ns"]), arrive, row)
    env.run()

    with (DAYS / name / "departures.csv").open() as expected:
        assert departures == [
            tuple(map(int, row.values()))
            for row in csv.DictReader(expected)
            if int(row["source"]) == node
        ]
