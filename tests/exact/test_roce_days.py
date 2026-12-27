"""Small mixed and marked runs from the Days scalar engine."""

import tomllib
from pathlib import Path

import pytest

from ns.utils.schedule import seconds
from scripts.compare_days import simulate
from scripts.days_reference import flow, line, tcp, traffic


def pair(options: str) -> str:
    settings = f"""[flow.traffic.roce]
congestion_control = "none"
retransmit_timeout_ns = 0
{options}"""
    return flow("RoCE", traffic(300, 100, interval_ns=42) + settings)


def test_ordinary_card_keeps_its_event_count(tmp_path: Path) -> None:
    topology = line(rate_bps=8_000_000_000, capacity=0)
    sources = (
        flow("TCP", tcp(6000, "TCPReno"))
        + flow("PacketDistribution", traffic(6000))
        + flow("TCP", tcp(6000, "TCPCubic"), 1, 0)
    )
    counts = simulate(tomllib.loads(topology + sources), tmp_path)
    # Measured before adding RoCE. No extra timer or service event per host.
    assert counts.delivered == 18
    assert counts.events == 228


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
        "0,0,tcp_data,100,0;3;4,0,0",
        "18,3,data,100,0;3;4,0,0",
        "24,0,tcp_data,100,0;3;4,0,0",
        "30,1,roce_data,100,0;3;4,0,0",
        "36,2,roce_data,100,0;3;4,0,0",
    ]
    assert (tmp_path / "departures.csv").read_text().splitlines()[1:] == [
        "30,100,0,0,3"
    ]


def test_marked_pair_uses_the_reverse_route_and_a_short_ack(tmp_path: Path) -> None:
    topology = line(
        switch="""ecn_capacity_bytes = 1100
ecn = { kmin_bytes = 1, kmax_bytes = 1, pmax = 1 }"""
    )
    source = pair("ack_every_packets = 2\nack_size_bytes = 30\nwindow_bytes = 101")
    simulate(tomllib.loads(topology + source), tmp_path)
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "1,0,roce_ack,30,1;5;2,3,0",
        "6,0,roce_data,100,0;3;4,3,1",
        "7,0,roce_ack,30,1;5;2,3,0",
        "12,0,roce_data,100,0;3;4,3,1",
        "18,0,roce_data,100,0;3;4,3,1",
    ]
    arrivals = (tmp_path / "arrivals.csv").read_text().splitlines()
    assert [row for row in arrivals if "feedback" in row] == [
        "1,1320,feedback,0,2",
        "7,2440,feedback,0,2",
    ]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ('recovery = "other"', "go_back_n"),
        ('recovery = "selective"', "retransmit_timeout_ns"),
        ("reorder_packets = 10", "selective"),
        ("retry_limit = 1", "selective"),
        ("feedback_priority = 8", "feedback_priority"),
        ("variable_window = true\nwindow_bytes = 150", "variable_window"),
        ("window_bytes = 100\nack_every_packets = 2", "window"),
    ],
)
def test_invalid_or_unsupported_options(
    tmp_path: Path,
    options: str,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        simulate(tomllib.loads(line() + pair(options)), tmp_path)


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("reorder_packets", None),
        ("retry_limit", None),
        ("reorder_packets", 0),
        ("retry_limit", 0),
        ("ack_every_packets", 2),
        ("duplicate_ack", False),
        ("ack_size_bytes", 31),
    ],
)
def test_selective_needs_a_window_retries_and_one_ack_per_frame(
    tmp_path: Path,
    setting: str,
    value: int | None,
) -> None:
    options = 'recovery = "selective"\nreorder_packets = 2\nretry_limit = 3'
    scenario = tomllib.loads(line() + pair(options))
    settings = scenario["flow"][0]["traffic"]["roce"]
    settings["retransmit_timeout_ns"] = 5000
    if value is None:
        del settings[setting]
    else:
        settings[setting] = value
    with pytest.raises(ValueError, match=setting):
        simulate(scenario, tmp_path)


def test_nack_only_recovery_requires_an_explicit_zero_timeout(tmp_path: Path) -> None:
    scenario = tomllib.loads(line() + pair(""))
    del scenario["flow"][0]["traffic"]["roce"]["retransmit_timeout_ns"]
    with pytest.raises(ValueError, match="retransmit_timeout_ns"):
        simulate(scenario, tmp_path)


def test_roce_requires_a_byte_size_even_without_a_duration(tmp_path: Path) -> None:
    scenario = tomllib.loads(line() + pair(""))
    del scenario["flow"][0]["traffic"]["size"]
    with pytest.raises(ValueError, match="size"):
        simulate(scenario, tmp_path)


def test_separate_feedback_priority_does_not_hide_invalid_data_priority(
    tmp_path: Path,
) -> None:
    scenario = tomllib.loads(line() + pair("feedback_priority = 1"))
    scenario["flow"][0]["priority"] = 8
    with pytest.raises(ValueError, match="priority"):
        simulate(scenario, tmp_path)
