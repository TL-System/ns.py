"""HPCC settings and ordering from Days' src/scenario/compile.rs."""

import tomllib
from pathlib import Path

import pytest

from scripts.compare_days import flow_key, simulate
from scripts.days_reference import line, roce


def hpcc(options: str = "", pair: str = "") -> str:
    return roce(
        1500,
        "hpcc",
        f"""{pair}
[flow.traffic.hpcc]
base_rtt_ns = 5000
{options}""",
    )


def test_omitted_increase_sorts_like_an_explicit_80_bytes() -> None:
    flows = tomllib.loads(hpcc() + hpcc("ai_bytes = 80") + hpcc("ai_bytes = 81"))["flow"]
    default, same, larger = map(flow_key, flows)
    assert default == same != larger
    assert sorted([larger, default]) == [default, larger]


def test_fixed_rate_precedes_hpcc_then_controller_options_break_ties(
    tmp_path: Path,
) -> None:
    # The omitted maximum sorts as zero. Only after the rate keys do the
    # per-hop bytes and then the feedback priority break a tie.
    sources = (
        hpcc("int_bytes_per_hop = 4\nmax_rate_bps = 8000000000")
        + hpcc("int_bytes_per_hop = 8", "feedback_priority = 1")
        + roce(1500, "none")
        + hpcc("int_bytes_per_hop = 9")
    )
    simulate(tomllib.loads(line() + sources), tmp_path)
    packets = (tmp_path / "packets.csv").read_text().splitlines()
    assert [p for p in packets if "_data" in p] == [
        "24,0,roce_data,1000,0;3;4,3,0",
        "30,1,hpcc_data,1016,0;3;4,3,0",
        "36,2,hpcc_data,1018,0;3;4,3,0",
        "42,3,hpcc_data,1008,0;3;4,3,0",
        "48,0,roce_data,500,0;3;4,3,0",
        "54,1,hpcc_data,516,0;3;4,3,0",
        "60,2,hpcc_data,518,0;3;4,3,0",
        "66,3,hpcc_data,508,0;3;4,3,0",
    ]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (roce(1000, "hpcc"), "base_rtt_ns"),
        (roce(1000, "none", "[flow.traffic.hpcc]\nbase_rtt_ns = 1000"), "hpcc"),
        (hpcc(pair="window_bytes = 0"), "window"),
        (hpcc(pair="variable_window = false"), "window"),
        (hpcc(pair='recovery = "selective"'), "Go-back-N"),
        (hpcc("min_rate_bps = 0"), "min_rate_bps"),
        (hpcc("max_rate_bps = 0"), "max_rate_bps"),
        (hpcc("base_rtt = 20"), "base_rtt"),
        (hpcc("[flow.traffic.dcqcn]\nmax_rate_gbps = 8"), "dcqcn"),
    ],
)
def test_hpcc_options_must_match_the_transport(
    tmp_path: Path,
    source: str,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        simulate(tomllib.loads(line() + source), tmp_path)


def test_days_rejects_a_selective_pair_beside_hpcc(tmp_path: Path) -> None:
    selective = roce(
        1000,
        "none",
        'recovery = "selective"\nreorder_packets = 4\nretry_limit = 3',
    )
    with pytest.raises(ValueError, match="selective"):
        simulate(tomllib.loads(line() + hpcc() + selective), tmp_path)
