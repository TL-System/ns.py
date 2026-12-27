"""Replay genuine CPU feedback and compare explicitly aligned finite TCP flows."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import simpy

from ns.flow.cc import TCPReno
from ns.flow.cubic import TCPCubic
from ns.flow.flow import Flow
from ns.packet.packet import Packet
from ns.packet.sink import PacketSink
from ns.packet.tcp_generator import TCPPacketGenerator
from ns.packet.tcp_sink import TCPSink
from ns.port.port import Port
from ns.port.wire import Wire
from ns.utils.schedule import seconds, to_ns

REFERENCE = Path(__file__).resolve().parents[1] / "reference"
FIXTURE = json.loads((REFERENCE / "days_tcp.json").read_text())
CASES = {case["name"]: case for case in FIXTURE["cases"]}
type Row = dict[str, Any]
type Record = tuple[int, float, int]


def controller(case: Row) -> TCPReno | TCPCubic:
    inputs = case["input"]
    initial = inputs["initial_control"]
    cls = TCPReno if inputs["controller"] == "reno" else TCPCubic
    return cls(
        mss=inputs["mss_bytes"],
        cwnd=initial["cwnd_bytes"],
        ssthresh=initial["ssthresh_bytes"],
    )


def assert_control(sender: TCPPacketGenerator, expected: Row) -> None:
    """Compare all controller state in Days' integer units."""
    cc = sender.congestion_control
    assert sender.dupack == expected["duplicate_acks"]
    assert (sender.recovery_high_sequence or 0) == expected["recovery_high_sequence"]
    phase = 2 if sender.in_fast_recovery else int(cc.cwnd >= cc.ssthresh)
    assert phase == expected["phase"]
    if isinstance(cc, TCPCubic):
        assert cc.cwnd_scaled == expected["cwnd_scaled"]
        assert cc.ssthresh_scaled == expected["ssthresh_scaled"]
        assert cc.cwnd_bytes == expected["cwnd_bytes"]
        assert cc.ssthresh_scaled * cc.mss // cc.scale == expected["ssthresh_bytes"]
        assert cc.w_est_scaled == expected["ca_credit"]
        assert cc.w_max_scaled == expected["w_max_scaled"]
        assert cc.w_last_max_scaled == expected["w_last_max_scaled"]
        assert cc.epoch_start_ns == expected["epoch_start_ns"]
        assert cc.srtt_ns == expected["srtt_ns"]
        assert cc.k_ns == expected["k_ns"]
    else:
        assert cc.cwnd == expected["cwnd_bytes"]
        assert cc.ssthresh == expected["ssthresh_bytes"]
        assert cc.ca_credit == expected["ca_credit"]


def replay(case: Row, *, recovery_rtt: bool = True) -> None:
    """Feed the recorded ACKs to a real sender. Let its own timer expire."""
    env = simpy.Environment()
    flow = Flow(0, "source", "sink", size=case["input"]["total_bytes"])
    sender = TCPPacketGenerator(env, flow, controller(case))
    sender.out = PacketSink(env)
    for transition in case["output"]["transitions"]:
        now = transition["time_ns"]
        env.run(until=seconds(now))
        assert_control(sender, transition["before"])
        feedback = transition["input"]
        assert sender.bytes_in_flight == feedback["flight_size_bytes"]
        kind = feedback["kind"]
        if kind in ("timeout", "duplicate_ack"):
            assert sender.next_seq == feedback["recovery_high_sequence"]
        if kind == "timeout":
            assert sender.timer is not None
            assert sender.timer.timer_expiry == seconds(now)
            while env.peek() == env.now:
                env.step()
        else:
            ack = Packet(env.now, case["input"]["ack_bytes"], 0, flow_id=10000)
            if kind == "new_ack":
                ack.ack = sender.last_ack + feedback["acknowledged_bytes"]
                assert ack.ack == feedback["acknowledgment"]
                if recovery_rtt or not sender.in_fast_recovery:
                    ack.sent_time = seconds(now - feedback["rtt_sample_ns"])
            else:
                assert kind == "duplicate_ack"
                ack.ack = sender.last_ack
            sender.put(ack)
        assert_control(sender, transition["after"])
    assert sender.last_ack == case["output"]["highest_ack"]


def test_cpu_provenance_and_real_loss_coverage() -> None:
    reference = FIXTURE["reference"]
    assert reference["revision"] == "fa99eb32e57762c635f57904a269093d93f4fcbf"
    assert reference["backend"] == "cpu"
    assert reference["workers"] == 2
    assert reference["observation_mode"] == "full"
    assert reference["scalar_equal"] is True
    for filename, key in [
        ("days_tcp.rs", "helper_source_sha256"),
        ("days_tcp.Cargo.lock", "helper_lock_sha256"),
    ]:
        assert (
            hashlib.sha256((REFERENCE / filename).read_bytes()).hexdigest()
            == (reference[key])
        )
    for case in CASES.values():
        output = case["output"]
        assert output["pending_events"] == output["resident_packets"] == 0
        assert output["highest_ack"] == case["input"]["total_bytes"]
        assert output["bytes_in_flight"] == 0
        if case["input"]["bottleneck_loss"]:
            assert output["dropped_packets"] > 0
            assert any(p.get("retransmission") for p in output["packets"])
    assert any(
        t["input"]["kind"] == "timeout"
        for t in CASES["reno_bottleneck_timeout"]["output"]["transitions"]
    )
    for name in ("reno_bottleneck_loss", "cubic_bottleneck_loss"):
        transitions = CASES[name]["output"]["transitions"]
        assert any(
            t["before"]["phase"] == 0 and t["after"]["phase"] == 2 for t in transitions
        )
        assert any(
            t["input"]["kind"] == "new_ack"
            and t["before"]["phase"] == t["after"]["phase"] == 2
            for t in transitions
        )  # a real partial recovery ACK
        assert any(
            t["before"]["phase"] == 2 and t["after"]["phase"] == 1 for t in transitions
        )


@pytest.mark.parametrize("name", CASES)
def test_controller_replays_actual_cpu_feedback(name: str) -> None:
    replay(CASES[name])


def test_timeout_fixture_records_its_one_packet_waiting_room() -> None:
    case = CASES["reno_bottleneck_timeout"]
    assert case["input"]["waiting_capacity_packets"] == 1
    assert case["input"]["total_bytes"] == 6 * case["input"]["mss_bytes"] + 123
    assert case["output"]["dropped_packets"] == 2
    assert (
        sum(t["input"]["kind"] == "timeout" for t in case["output"]["transitions"]) == 1
    )


class Recorder:
    """Record sequence or ACK bytes, packet size and exact nanoseconds."""

    def __init__(
        self,
        env: simpy.Environment,
        downstream: Any,
        records: list[Record],
    ) -> None:
        self.env = env
        self.downstream = downstream
        self.records = records

    def put(self, packet: Packet) -> object:
        identity = packet.packet_id if packet.ack is None else packet.ack
        self.records.append((identity, packet.size, to_ns(self.env.now)))
        return self.downstream.put(packet)


def expected_records(case: Row, records: list[Row], kind: str) -> list[Record]:
    packets = {p["packet_id"]: p for p in case["output"]["packets"]}
    field = "acknowledgment" if kind == "ack" else "sequence"
    return [
        (p[field], p["size_bytes"], r["time_ns"])
        for r in records
        if (p := packets[r["packet_id"]])["kind"] == kind
    ]


@pytest.mark.parametrize("name", CASES)
def test_aligned_end_to_end_packet_departures_and_acks(name: str) -> None:
    case = CASES[name]
    inputs, expected = case["input"], case["output"]
    env = simpy.Environment()
    flow = Flow(0, "source", "sink", size=inputs["total_bytes"])
    sender = TCPPacketGenerator(env, flow, controller(case))
    receiver = TCPSink(env)
    forward = Port(env, rate=inputs["source_rate_bps"])
    reverse = Port(env, rate=inputs["rate_bps"])

    def delay() -> float:
        return seconds(inputs["propagation_ns"])

    data_departures: list[Record] = []
    data_arrivals: list[Record] = []
    ack_departures: list[Record] = []
    ack_arrivals: list[Record] = []
    sender.out, receiver.out = forward, reverse
    data, feedback = Wire(env, delay), Wire(env, delay)
    forward.out = Recorder(env, data, data_departures)
    reverse.out = Recorder(env, feedback, ack_departures)
    feedback.out = Recorder(env, sender, ack_arrivals)
    if inputs["bottleneck_loss"]:
        port = Port(
            env, inputs["rate_bps"], waiting_limit=inputs["waiting_capacity_packets"]
        )
        data.out = port
        data = Wire(env, delay)
        port.out = Recorder(env, data, data_departures)
    data.out = Recorder(env, receiver, data_arrivals)
    env.run(until=seconds(inputs["stop_time_ns"]))

    assert data_departures == expected_records(case, expected["departures"], "data")
    assert ack_departures == expected_records(case, expected["departures"], "ack")
    delivered = [r for r in expected["arrivals"] if r["disposition"] == "delivered"]
    assert data_arrivals == expected_records(case, delivered, "data")
    assert ack_arrivals == expected_records(case, expected["arrivals"], "ack")
    assert receiver.bytes_delivered == sender.last_ack == inputs["total_bytes"]
    assert sender.bytes_in_flight == 0
    assert not sender.segment_state and not sender.timers
    assert len(ack_arrivals) == expected["feedback_packets"]
    if not inputs["bottleneck_loss"]:
        assert len(ack_arrivals) == 13
        assert data_arrivals[-1][1] == 123
    assert_control(sender, expected["transitions"][-1]["after"])


@pytest.mark.parametrize("name", ["reno_avoidance", "cubic_avoidance"])
def test_reference_comparator_rejects_one_mss_transition_change(name: str) -> None:
    changed = deepcopy(CASES[name])
    after = changed["output"]["transitions"][0]["after"]
    after["cwnd_bytes"] += 512
    after["cwnd_scaled"] += TCPCubic.scale
    with pytest.raises(AssertionError):
        replay(changed)


@pytest.mark.parametrize("mutation", ["identity", "one_nanosecond"])
def test_reference_comparator_rejects_departure_change(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    name = "reno_growth_short_tail"
    changed = deepcopy(CASES[name])
    if mutation == "identity":
        changed["output"]["packets"][0]["sequence"] += 512
    else:
        changed["output"]["departures"][0]["time_ns"] += 1
    monkeypatch.setitem(CASES, name, changed)
    with pytest.raises(AssertionError):
        test_aligned_end_to_end_packet_departures_and_acks(name)


def test_cubic_recovery_requires_attempt_timestamps() -> None:
    with pytest.raises(AssertionError):
        replay(CASES["cubic_bottleneck_loss"], recovery_rtt=False)


@pytest.mark.parametrize("field", ["cwnd_scaled", "srtt_ns", "ca_credit"])
def test_cubic_rejects_one_unit_of_rounding_error(field: str) -> None:
    case = deepcopy(CASES["cubic_avoidance"])
    case["output"]["transitions"][-1]["after"][field] += 1
    with pytest.raises(AssertionError):
        replay(case)
