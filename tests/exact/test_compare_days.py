"""End-to-end comparisons from scenario inputs, without a Days installation."""

import json
import tomllib
from pathlib import Path

import pytest
import simpy

from ns.packet.packet import Packet
from ns.port.port import Port
from ns.utils.schedule import seconds
from scripts import compare_days
from scripts.compare_days import compare, first_difference, main, simulate
from scripts.days_reference import FIXTURES, PACKET_FILES, flow, network, tcp, traffic


@pytest.mark.parametrize("name", ["fifo", "sp", "drr", "wrr", "wfq", "reno", "cubic"])
def test_days_bytes(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reference = FIXTURES / name
    assert main([str(reference), "--output", str(tmp_path)]) == 0
    message = capsys.readouterr().out
    assert "byte for byte" in message
    assert "ns.topos" in message
    assert "may differ" not in message
    for file in PACKET_FILES:
        assert (tmp_path / file).read_bytes() == (reference / file).read_bytes()


def test_dctcp_bytes_with_a_test_only_step_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reference = FIXTURES / "dctcp"
    scenario = json.loads(reference.with_suffix(".json").read_text())["scenario"]
    step = scenario["switch"].pop("ecn")
    threshold = step["kmin_bytes"]
    assert threshold == step["kmax_bytes"] and step["pmax"] == 1

    class StepPort(Port):
        """This case has a single input to each port and no drops."""

        def put(self, packet: Packet) -> simpy.Event | None:
            waiting = self.byte_size - self.busy_packet_size + packet.size
            if packet.ect and waiting >= threshold:
                packet.ce = True
            return super().put(packet)

    monkeypatch.setattr(compare_days, "Port", StepPort)
    simulate(scenario, tmp_path)
    assert first_difference(reference, tmp_path) is None


def test_tcp_flow_ids_use_zero_interval_then_reno_before_cubic(tmp_path: Path) -> None:
    topology = network("edges = [[0, 1]]\nhosts = [0, 1]")
    sources = flow("PacketDistribution", traffic(1, 100, interval_ns=1))
    for cc, interval in [("TCPCubic", 2), ("TCPReno", 3)]:
        params = traffic(300, 100, interval_ns=interval)
        sources += flow("TCP", params + f'[flow.traffic.tcp]\ncc_algorithm = "{cc}"')
    scenario = tomllib.loads(topology + sources)
    scenario["duration"] = seconds(1)
    simulate(scenario, tmp_path)
    # Three reservations on host 0 of 6. Only Reno opens with a second MSS.
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "0,0,tcp_data,100,0;3;4,0,0", "6,1,tcp_data,100,0;3;4,0,0",
        "12,2,data,100,0;3;4,0,0", "18,0,tcp_data,100,0;3;4,0,0",
    ]


@pytest.mark.parametrize("cc", ["TCPReno", "TCPCubic"])
@pytest.mark.parametrize("extra_ns", [-1, 0, 1])
def test_feedback_at_timeout_through_two_hosts_and_switches(
    tmp_path: Path, cc: str, extra_ns: int,
) -> None:
    # Three links per direction at 1 ns/byte and four host propagations
    # leave the two middle-link delays to complete the initial 1 s RTO.
    delay = (1_000_000_000 - 3 * (1000 + 40) - 4 * 1000) // 2 + extra_ns
    topology = network(
        "edges = [[0, 1]]\nhosts = [0, 1]",
        link=f"""[link]
propagation_ns = 1000
edge_attributes = [{{ propagation_ns = {delay}, rate_bps = 8000000000 }}]""",
    )
    scenario = tomllib.loads(topology + flow("TCP", tcp(1000, cc)))
    scenario["duration"] = 2.1
    counts = simulate(scenario, tmp_path)
    attempts = 2 if extra_ns > 0 else 1
    assert counts.packets == 2 * attempts
    assert counts.delivered == attempts
    feedback = (tmp_path / "arrivals.csv").read_text().splitlines()
    assert f"1,{1_000_000_000 + 2 * extra_ns},feedback,0,2" in feedback


def test_warns_for_a_flow_with_several_shortest_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    topology = network("edges = [[0, 1], [1, 3], [0, 2], [2, 3]]\nhosts = [0, 3]")
    source = flow("PacketDistribution", traffic(1000), 0, 3)
    simulate(tomllib.loads(topology + source), tmp_path)
    warning = capsys.readouterr().out
    assert "several shortest paths" in warning
    assert "may differ" in warning


def test_checked_files_cannot_be_the_output(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="separate output"):
        compare(tmp_path, tmp_path)


@pytest.mark.parametrize(
    ("discipline", "classes"),
    [
        ("FIFO", ""), ("SP", ""), ("SP", "priorities = []"),
        ("DRR", "weights = [7]"), ("WRR", "weights = [2]"), ("WFQ", "weights = [5]"),
    ],
)
def test_origin_breaks_a_tie_even_when_the_loser_departed_first(
    tmp_path: Path, discipline: str, classes: str,
) -> None:
    # Link 6 departs at 5 ns, link 4 at 7 ns. Both arrive at port 7 at 8 ns.
    # Two flows share one class, including SP's default priority.
    topology = network(
        "edges = [[2, 1], [0, 2]]\nhosts = [2, 0, 1]",
        capacity=1,
        discipline=discipline,
        switch=classes,
        port_rate=3_000_000_000,
        link="""[link]
propagation_ns = 0
edge_attributes = [
 { propagation_ns = 3, rate_bps = 4000000000 },
 { propagation_ns = 1, rate_bps = 2000000000 }
]""",
    )
    sources = "".join(
        flow("PacketDistribution", traffic(1, 1), src, 2) for src in (1, 0)
    )
    simulate(tomllib.loads(topology + sources), tmp_path)
    assert (tmp_path / "arrivals.csv").read_text().splitlines()[1:] == [
        "0,3,admitted,4,0", "1,3,admitted,6,1", "0,8,admitted,7,4",
        "1,8,dropped,7,6", "0,11,delivered,2,7",
    ]
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "0,0,data,1,0;4;7,3,0", "1,1,data,1,1;6;7,2,0",
    ]


@pytest.mark.parametrize("discipline", ["DRR", "WRR", "WFQ"])
def test_weighted_discipline_needs_a_class_table(
    tmp_path: Path, discipline: str,
) -> None:
    scenario = network("edges = [[0, 1]]\nhosts = [0, 1]", discipline=discipline)
    with pytest.raises(ValueError, match="weights"):
        simulate(tomllib.loads(scenario), tmp_path)


def test_duration_includes_its_last_ns_but_no_future_arrival(tmp_path: Path) -> None:
    topology = network(
        "edges = [[2, 1], [0, 2]]\nhosts = [2, 0, 1]",
        port_rate=3_000_000_000, link="[link]\npropagation_ns = 1",
    )
    source = flow("PacketDistribution", traffic(12, 1, 0, 1), 0, 2)
    scenario = tomllib.loads(topology + source)
    scenario["duration"] = seconds(3)
    simulate(scenario, tmp_path)
    assert (tmp_path / "departures.csv").read_text().splitlines()[1:] == ["0,3,0,0,4"]
    assert len((tmp_path / "arrivals.csv").read_text().splitlines()) == 1
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        f"{i},0,data,1,0;4;7,0,0" for i in (0, 10, 20, 30)
    ]


def test_flow_order_includes_a_source_beyond_the_cutoff(tmp_path: Path) -> None:
    topology = network("edges = [[2, 1], [0, 1]]\nhosts = [2, 0]")
    timed = traffic(3, 1, 0, 2).replace("size = 3", "duration = 0.000000003")
    sources = flow("PacketDistribution", timed, 2, 0)
    sources += flow("PacketDistribution", traffic(1, 1, 0, 2), 2, 0)
    sources = sources.replace("graph =", "priority = 1\ngraph =")
    sources += flow("PacketDistribution", traffic(1, 1, 8, 2), 2, 0)
    scenario = tomllib.loads(topology + sources)
    scenario["duration"] = seconds(3)
    simulate(scenario, tmp_path)
    # Host 2 owns process 1 of 8. The priority-zero flow reserves packet 1
    # even though its first transmission is beyond the simulation cutoff.
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "9,1,data,1,1;7;4;2,3,0",
        "17,2,data,1,1;7;4;2,2,0",
        "25,2,data,1,1;7;4;2,1,0",
    ]


def test_first_difference_gives_both_event_keys_and_preserves_newlines(
    tmp_path: Path,
) -> None:
    expected, actual = tmp_path / "days", tmp_path / "python"
    expected.mkdir()
    actual.mkdir()
    header = b"payload,time_ns,link,source,target\n"
    (expected / "departures.csv").write_bytes(header + b"8,100,3,3,4\n")
    (actual / "departures.csv").write_bytes(header + b"9,101,4,4,5\n")
    message = first_difference(expected, actual)
    assert message is not None
    assert "departures.csv" in message and "row 2" in message
    assert "time_ns=100 process=3 packet=8" in message
    assert "time_ns=101 process=4 packet=9" in message
    assert "8,100,3,3,4" in message and "9,101,4,4,5" in message
    (actual / "departures.csv").write_bytes(header + b"8,100,3,3,4\r\n")
    message = first_difference(expected, actual)
    assert message is not None and r"\r\n" in message
    (actual / "departures.csv").write_bytes(header)
    message = first_difference(expected, actual)
    assert message is not None and "EOF" in message


def test_arrival_difference_uses_the_receiving_process(tmp_path: Path) -> None:
    expected, actual = tmp_path / "days", tmp_path / "python"
    for folder, node in [(expected, 7), (actual, 9)]:
        folder.mkdir()
        (folder / "departures.csv").write_bytes(b"payload,time_ns,link,source,target\n")
        (folder / "arrivals.csv").write_bytes(
            b"payload,time_ns,disposition,node,link\n"
            + f"3,8,dropped,{node},5\n".encode()
        )
    message = first_difference(expected, actual)
    assert message is not None and "arrivals.csv row 2" in message
    assert "time_ns=8 process=7 packet=3" in message
    assert "time_ns=8 process=9 packet=3" in message
