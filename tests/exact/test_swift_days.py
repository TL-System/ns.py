"""The Swift options, flow ordering and token reservations of Days."""

import tomllib
from decimal import Decimal
from pathlib import Path

import pytest

from scripts.compare_days import simulate
from scripts.days_reference import flow, line, roce, traffic


def swift(options: str = "", pair: str = "", ack: int = 64) -> str:
    return flow(
        "RoCE",
        traffic(100, 100)
        + f"""[flow.traffic.roce]
congestion_control = "swift"
retransmit_timeout_ns = 30000
ack_size_bytes = {ack}
{pair}
[flow.traffic.swift]
{options}""",
    )


def test_order_uses_rounded_windows_then_receiver_before_gains(tmp_path: Path) -> None:
    # The first two initial windows round to the same Q16 value. Receiver
    # service rate then precedes ai, feedback priority and ACK size.
    sources = swift("initial_cwnd_packets = 1.000001\nrx_service_gbps = 1.000000001", ack=41)
    sources += swift("ai = 2\nrx_service_gbps = 1", "feedback_priority = 2", ack=42)
    sources += swift("initial_cwnd_packets = 0.5", ack=43)
    sources += flow(
        "RoCE",
        traffic(100, 100)
        + '[flow.traffic.roce]\ncongestion_control = "none"\nretransmit_timeout_ns = 0',
    )
    simulate(tomllib.loads(line() + sources, parse_float=Decimal), tmp_path)

    # Four pace tokens at host 0. Three drain tokens at host 1.
    assert (tmp_path / "packets.csv").read_text().splitlines()[1:] == [
        "19,0,roce_ack,64,1;5;2,3,0",
        "24,0,roce_data,100,0;3;4,3,0",
        "25,1,swift_ack,43,1;5;2,3,0",
        "30,1,swift_data,100,0;3;4,3,0",
        "31,2,swift_ack,42,1;5;2,3,0",
        "36,2,swift_data,100,0;3;4,3,0",
        "37,3,swift_ack,41,1;5;2,3,0",
        "42,3,swift_data,100,0;3;4,3,0",
    ]


def test_no_timeout_can_leave_a_delayed_ack_pending(tmp_path: Path) -> None:
    source = roce(3000, "swift", "ack_every_packets = 3\n[flow.traffic.swift]")
    source = source.replace("retransmit_timeout_ns = 30000", "retransmit_timeout_ns = 0")
    counts = simulate(tomllib.loads(line() + source), tmp_path)
    assert (counts.delivered, counts.packets) == (1, 1)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (roce(1000, "swift"), "traffic.swift"),
        (roce(1000, "none", "[flow.traffic.swift]"), "swift"),
        (swift(pair="window_bytes = 0"), "window"),
        (swift(pair="variable_window = true"), "window"),
        (swift(pair='recovery = "selective"'), "Go-back-N"),
        (swift("[flow.traffic.dcqcn]\nmax_rate_gbps = 8"), "dcqcn"),
        (swift("[flow.traffic.hpcc]\nbase_rtt_ns = 3000"), "hpcc"),
        (swift("base_target_ns = 1.5"), "base_target_ns"),
        (swift("rx_service_gbps = 0.0000000001"), "rx_service_gbps"),
        (swift("rx_pckts = 3"), "rx_pckts"),
        (swift() + roce(1000, "hpcc", "[flow.traffic.hpcc]\nbase_rtt_ns = 5000"), "HPCC.*Swift"),
        (flow("PacketDistribution", traffic(100) + "[flow.traffic.swift]"), "RoCE"),
    ],
)
def test_incompatible_or_misspelled_swift_options(
    tmp_path: Path, source: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        simulate(tomllib.loads(line() + source, parse_float=Decimal), tmp_path)
