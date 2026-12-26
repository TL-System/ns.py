"""Small mixed and marked runs from the Days scalar engine."""

import tomllib
from pathlib import Path

import pytest

from ns.utils.schedule import seconds
from scripts.compare_days import simulate
from scripts.days_reference import flow, line, traffic


def pair(options: str) -> str:
    settings = f"""[flow.traffic.roce]
congestion_control = "none"
retransmit_timeout_ns = 0
{options}"""
    return flow("RoCE", traffic(300, 100, interval_ns=42) + settings)


def test_only_a_served_sender_has_a_frame_at_the_cutoff(tmp_path: Path) -> None:
    params = traffic(300, 100) + '[flow.traffic.tcp]\ncc_algorithm = "TCPReno"'
    sources = (
        pair("feedback_priority = 1\nack_every_packets = 1")
        + pair("ack_every_packets = 2")
        + flow("PacketDistribution", traffic(1, 100, interval_ns=1))
        + flow("TCP", params)
    )
    scenario = tomllib.loads(line() + sources)
    scenario["duration"] = seconds(101)
    simulate(scenario, tmp_path)
    # Reno then both pairs (feedback priority breaks the tie), then plain
    # data. Each pair reserves a token, 6 and 12, outside the packet CSV.
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "0,0,tcp_data,100,0;3;4,0,0", "18,3,data,100,0;3;4,0,0",
        "24,0,tcp_data,100,0;3;4,0,0", "30,1,roce_data,100,0;3;4,0,0",
        "36,2,roce_data,100,0;3;4,0,0",
    ]
    assert (tmp_path / "departures.csv").read_text().splitlines()[1:] == [
        "30,100,0,0,3"
    ]


def test_marked_pair_uses_the_reverse_route_and_a_short_ack(tmp_path: Path) -> None:
    topology = line(switch="""ecn_capacity_bytes = 1100
ecn = { kmin_bytes = 1, kmax_bytes = 1, pmax = 1 }""")
    source = pair("ack_every_packets = 2\nack_size_bytes = 30\nwindow_bytes = 101")
    simulate(tomllib.loads(topology + source), tmp_path)
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "1,0,roce_ack,30,1;5;2,3,0", "6,0,roce_data,100,0;3;4,3,1",
        "7,0,roce_ack,30,1;5;2,3,0", "12,0,roce_data,100,0;3;4,3,1",
        "18,0,roce_data,100,0;3;4,3,1",
    ]
    arrivals = (tmp_path / "arrivals.csv").read_text().splitlines()
    assert [row for row in arrivals if "feedback" in row] == [
        "1,1320,feedback,0,2", "7,2440,feedback,0,2",
    ]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ('recovery = "selective"', "go_back_n"),
        ("reorder_packets = 10", "selective"),
        ("retry_limit = 1", "selective"),
        ("feedback_priority = 8", "feedback_priority"),
        ("variable_window = true\nwindow_bytes = 150", "variable_window"),
        ("window_bytes = 100\nack_every_packets = 2", "window"),
    ],
)
def test_invalid_or_unsupported_options(
    tmp_path: Path, options: str, message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        simulate(tomllib.loads(line() + pair(options)), tmp_path)


def test_a_timeout_is_required_even_for_nack_only_recovery(tmp_path: Path) -> None:
    scenario = tomllib.loads(line() + pair(""))
    del scenario["flow"][0]["traffic"]["roce"]["retransmit_timeout_ns"]
    with pytest.raises(ValueError, match="retransmit_timeout_ns"):
        simulate(scenario, tmp_path)
