"""Small packet traces from Days scalar for both uses of DCQCN."""

import tomllib
from decimal import Decimal
from pathlib import Path

import pytest

from ns.utils.schedule import seconds
from scripts.compare_days import simulate
from scripts.days_reference import flow, line, traffic

MARKED = line(
    rate_bps=8_000_000_000,
    delay_ns=1,
    capacity=0,
    switch="""ecn_capacity_bytes = 10000
ecn = { kmin_bytes = 1, kmax_bytes = 1, pmax = 1 }""",
)
PAIR = """[flow.traffic.roce]
retransmit_timeout_ns = 0
"""
CONTROL = """[flow.traffic.dcqcn]
max_rate_gbps = 8
"""


def test_rate_scaled_window_and_short_last_frame(tmp_path: Path) -> None:
    settings = (
        CONTROL
        + """min_rate_gbps = 1
g = 0
rate_decrease_interval_ns = 1
[flow.traffic.roce]
retransmit_timeout_ns = 0
ack_size_bytes = 20
variable_window = true
window_bytes = 201"""
    )
    source = flow("RoCE", traffic(650, 100, interval_ns=1) + settings)
    counts = simulate(tomllib.loads(MARKED + source), tmp_path)
    assert (counts.packets, counts.delivered) == (14, 7)
    rows = (tmp_path / "departures.csv").read_text().splitlines()
    assert [row for row in rows if row.endswith(",0,0,3")] == [
        "6,100,0,0,3",
        "12,200,0,0,3",
        "18,300,0,0,3",
        "24,466,0,0,3",
        "30,1266,0,0,3",
        "36,2066,0,0,3",
        "42,2816,0,0,3",
    ]


def test_order_uses_pacing_interval_then_controller_before_ack_size(
    tmp_path: Path,
) -> None:
    data = traffic(100, 100, interval_ns=1)
    sources = ""
    # The gains are distinct in Q63 but round to the same binary float.
    for ack, gain in [(33, "0.5000000000000000002"), (44, "0.5000000000000000001")]:
        pair = PAIR + f"ack_size_bytes = {ack}\n" + CONTROL + f"g = {gain}"
        sources += flow("RoCE", data + pair)
    sources += flow("DCQCN", data + CONTROL + "pacing_interval_ns = 100")
    fixed = PAIR + 'congestion_control = "none"\nack_size_bytes = 55'
    sources += flow("RoCE", data + fixed)
    sources += flow("DCQCN", data + CONTROL + "pacing_interval_ns = 101")
    sources += flow("PacketDistribution", traffic(100, 100, interval_ns=100))
    simulate(tomllib.loads(MARKED + sources, parse_float=Decimal), tmp_path)
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "1,0,roce_ack,55,1;5;2,3,0",
        "6,1,data,100,0;3;4,3,1",
        "7,3,roce_ack,44,1;5;2,3,0",
        "12,2,data,100,0;3;4,3,1",
        "13,4,roce_ack,33,1;5;2,3,0",
        "19,2,dcqcn_cnp,64,1;5;2,3,0",
        "25,5,dcqcn_cnp,64,1;5;2,3,0",
        "30,5,data,100,0;3;4,3,1",
        "36,0,roce_data,100,0;3;4,3,1",
        "42,3,roce_data,100,0;3;4,3,1",
        "48,4,roce_data,100,0;3;4,3,1",
    ]


def test_tick_beyond_stop_reserves_no_successor_id(tmp_path: Path) -> None:
    data = traffic(300, 100)
    sources = flow("DCQCN", data + CONTROL + "pacing_interval_ns = 100")
    sources += flow("RoCE", data + PAIR + 'congestion_control = "none"')
    scenario = tomllib.loads(MARKED + sources)
    scenario["duration"] = seconds(50)
    simulate(scenario, tmp_path)
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "6,1,data,100,0;3;4,0,0",
        "12,0,roce_data,100,0;3;4,0,0",
    ]


@pytest.mark.parametrize(
    "name", ["cnp_interval_ns", "cnp_priority", "pacing_interval_ns"]
)
def test_roce_refuses_plain_source_options(name: str, tmp_path: Path) -> None:
    source = flow("RoCE", traffic(1000) + PAIR + CONTROL + f"{name} = 1")
    with pytest.raises(ValueError, match=name):
        simulate(tomllib.loads(MARKED + source), tmp_path)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ("", "max_rate_gbps"),
        (CONTROL + "rate_gbps = 1.0000000005", "rate_gbps"),
        (CONTROL + "rate_gbps = 0.01", "minimum rate"),
        (CONTROL + "pacing_interval_ns = 0", "pacing_interval_ns"),
        (CONTROL + "cnp_priority = 8", "cnp_priority"),
        (CONTROL + "mi_factor = 1", "mi_factor"),
    ],
)
def test_invalid_dcqcn_settings(options: str, message: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=message):
        source = flow("DCQCN", traffic(1000) + options)
        simulate(tomllib.loads(MARKED + source), tmp_path)
