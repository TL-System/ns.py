"""Worked cases of PLB, computed by hand from the pseudocode of Falcon 1.2.0 §10.4.

Windows are in Q16 packets: 65536 is one packet. The labels were computed by a separate
program from the definition of the hash.
"""

import pytest

from ns.demux.flow_label import FlowLabels
from ns.flow.plb import PLB
from ns.topos.routing import spray_flow_key

ONE = 1 << 16
type State = tuple[int, int, int, int]


def tuned(attempts: int = 3) -> PLB:
    """Multiplier 1.5, threshold 0.5. With a target of 1000 ns, more than 1500 ns is congested."""
    return PLB(target_multiplier=1.5, congestion_threshold=0.5, attempt_threshold=attempts)


def state(plb: PLB) -> State:
    return plb.acked, plb.congested, plb.congested_rounds, plb.moves


def step(plb: PLB, before: State, packets: int, delay_ns: int, window: int) -> tuple[State, bool]:
    """Set the state, apply one ACK, and return the new state and whether the flow moves."""
    plb.acked, plb.congested, plb.congested_rounds, plb.moves = before
    moved = plb.on_ack(packets, delay_ns, 1000, window)
    return state(plb), moved


# 1. Is the ACK congested?


def test_a_delay_of_exactly_the_bound_is_not_congested() -> None:
    assert step(tuned(), (0, 0, 0, 0), 2, 1500, 8 * ONE) == ((2, 0, 0, 0), False)


def test_one_nanosecond_more_is_congested_and_all_packets_of_the_ack_count() -> None:
    assert step(tuned(), (0, 0, 0, 0), 2, 1501, 8 * ONE) == ((2, 2, 0, 0), False)


def test_the_default_multiplier_puts_the_bound_between_25249_and_25250_ns() -> None:
    plb = PLB()
    assert plb.target_multiplier_q16 == 66191
    assert not plb.is_congested(25249, 25000)
    assert plb.is_congested(25250, 25000)


# 2. Does the round end?


def test_a_full_window_ends_the_round_and_a_clean_round_resets_the_count() -> None:
    assert step(tuned(), (3, 0, 2, 0), 1, 100, 4 * ONE) == ((0, 0, 0, 0), False)


def test_a_window_of_four_and_a_half_packets_needs_five() -> None:
    assert step(tuned(), (3, 0, 2, 0), 1, 100, 294912) == ((4, 0, 2, 0), False)
    assert step(tuned(), (4, 0, 2, 0), 1, 100, 294912) == ((0, 0, 0, 0), False)


def test_with_a_window_below_one_packet_each_new_packet_is_a_round() -> None:
    assert step(tuned(), (0, 0, 0, 0), 1, 2000, 16384) == ((0, 0, 1, 0), False)


def test_a_repeated_ack_ends_no_empty_round() -> None:
    assert step(tuned(), (0, 0, 1, 0), 0, 9000, 16384) == ((0, 0, 1, 0), False)


def test_a_repeated_ack_can_end_a_round_whose_window_has_shrunk() -> None:
    assert step(tuned(), (4, 4, 1, 0), 0, 100, 3 * ONE) == ((0, 0, 2, 0), False)


# 3. Is the round congested?


def test_two_of_four_packets_are_congested_at_a_threshold_of_one_half() -> None:
    assert step(tuned(), (2, 2, 0, 0), 2, 100, 4 * ONE) == ((0, 0, 1, 0), False)


def test_two_of_five_are_not_and_break_the_row() -> None:
    assert step(tuned(), (2, 2, 2, 0), 3, 100, 4 * ONE) == ((0, 0, 0, 0), False)


# 4. Does the flow move?


def test_the_third_congested_round_in_a_row_moves_the_flow() -> None:
    assert step(tuned(), (0, 0, 2, 7), 4, 2000, 4 * ONE) == ((0, 0, 0, 8), True)


def test_the_second_does_not() -> None:
    assert step(tuned(), (0, 0, 1, 7), 4, 2000, 4 * ONE) == ((0, 0, 2, 7), False)


def test_with_a_threshold_of_one_each_congested_round_moves_the_flow() -> None:
    assert step(tuned(1), (0, 0, 0, 0), 4, 2000, 4 * ONE) == ((0, 0, 0, 1), True)


def test_one_clean_round_between_congested_ones_starts_the_row_again() -> None:
    plb = tuned()
    delays = [2000, 2000, 100, 2000, 2000, 2000]
    moves = [plb.on_ack(4, delay, 1000, 4 * ONE) for delay in delays]
    assert moves == [False, False, False, False, False, True]


# 5. The case that the authors of Falcon test in their simulator, Isekai (swift_test.cc, PlbTest).


def test_isekai() -> None:
    plb = PLB(target_multiplier=1.2, congestion_threshold=0.5, attempt_threshold=5)
    assert plb.target_multiplier_q16 == 78643

    acks = [(40, 1300), (25, 100), (70, 100), *[(70, 1300)] * 5, (33, 1300), (34, 100)]
    states = []
    for packets, delay in acks:
        plb.on_ack(packets, delay, 1000, 64 * ONE)
        states.append(state(plb))
    assert states == [
        (40, 40, 0, 0),
        (0, 0, 1, 0),
        (0, 0, 0, 0),
        (0, 0, 1, 0),
        (0, 0, 2, 0),
        (0, 0, 3, 0),
        (0, 0, 4, 0),
        (0, 0, 0, 1),
        (33, 33, 0, 1),
        (0, 0, 0, 1),
    ]


# 7. Labels. Their paths are in tests/topos/test_flow_labels.py.


def test_the_first_label_and_those_after_one_two_and_three_moves() -> None:
    labels = FlowLabels(42, spray_flow_key(42, 7, 0, 5))
    assert [labels.after(moves) for moves in range(4)] == [643263, 884988, 783371, 356510]


# 8. Admission


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"congestion_threshold": 65537 / 65536}, "congestion_threshold"),
        ({"attempt_threshold": 0}, "attempt_threshold"),
        ({"attempt_threshold": 1 << 32}, "attempt_threshold"),
        ({"attempt_threshold": 2.0}, "attempt_threshold"),
        ({"congestion_threshold": 0}, "congestion_threshold"),
        ({"target_multiplier": 0}, "target_multiplier"),
        ({"target_multiplier": 65536}, "target_multiplier"),
    ],
)
def test_settings_outside_their_range_are_refused(settings: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        PLB(**settings)
