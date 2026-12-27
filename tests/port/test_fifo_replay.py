"""Replay every plain FIFO switch egress in Days' scalar observations."""

import csv
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import simpy

from ns.packet.packet import Packet
from ns.port.port import Port
from ns.utils.schedule import Origin, call_at, to_ns

ROOT = Path(__file__).parents[1] / "reference" / "days"


def fifo_ports() -> Iterator[tuple[str, int]]:
    """Include idle ports, but leave marking and link flow control to the fabric."""
    for path in sorted(ROOT.glob("*.json")):
        fixture = json.loads(path.read_text())
        scenario = fixture["scenario"]
        switch = scenario["switch"]
        link = scenario.get("link", {})
        if (
            switch["discipline"] == "FIFO"
            and switch["drop"] == "TailDrop"
            and "ecn" not in switch
            and "pfc" not in link
            and "credit" not in link
        ):
            for process in fixture["logical_processes"]:
                if "switch" in process:
                    yield path.stem, process["id"]


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.mark.parametrize("name,source", list(fifo_ports()))
def test_fifo_replay(name: str, source: int) -> None:
    fixture = json.loads((ROOT / f"{name}.json").read_text())
    links = fixture["links"]
    link_id = fixture["logical_processes"][source]["egress_link"]
    link = links[link_id]
    directory = ROOT / name
    packets = {int(p["payload"]): p for p in rows(directory / "packets.csv")}
    env = simpy.Environment()
    port = Port(
        env,
        link["rate_bps"],
        origin=Origin(source),
        waiting_limit=fixture["scenario"]["switch"]["capacity"],
    )
    departures: list[tuple[int, ...]] = []

    class Recorder:
        def put(self, packet: Packet) -> None:
            # At a switch the next link's owner is the destination process.
            route = list(map(int, packets[packet.packet_id]["route"].split(";")))
            hop = route.index(link_id) + 1
            target = (
                links[route[hop]]["source_lp"]
                if hop < len(route)
                else link["target_lp"]
            )
            departures.append(
                (packet.packet_id, to_ns(env.now), link_id, source, target)
            )

    def arrive(row: dict[str, str]) -> None:
        payload = int(row["payload"])
        data = packets[payload]
        packet = Packet(
            env.now, int(data["size_bytes"]), payload, flow_id=int(data["flow"])
        )
        disposition = "dropped" if port.put(packet) is None else "admitted"
        assert disposition == row["disposition"], row

    port.out = Recorder()
    for row in rows(directory / "arrivals.csv"):
        if int(row["node"]) == source:
            call_at(env, int(row["time_ns"]), arrive, row)
    env.run(until=fixture["scenario"]["duration"])
    assert departures == [
        tuple(map(int, row.values()))
        for row in rows(directory / "departures.csv")
        if int(row["source"]) == source
    ]
