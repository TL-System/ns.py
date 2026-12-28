"""The recorded packets of each scenario must come out again, byte for byte."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from scripts.compare_days import first_difference
from tests.reference.scenarios.replay import FOLDER, NAMES, flow_seeds, load, simulate


@pytest.mark.parametrize("name", NAMES)
def test_the_recorded_packets_come_out_again(name: str, tmp_path: Path) -> None:
    simulate(load(name), tmp_path, flow_seeds(name))
    assert first_difference(FOLDER / name, tmp_path) is None


@pytest.mark.parametrize("name", ["ecmp_rail", "ring_allreduce"])
def test_the_recorder_agrees_with_a_reference_of_days(name: str, tmp_path: Path) -> None:
    """Without a new protocol, the same code writes the records of Days."""
    days = FOLDER.parent / "days"
    text = (days / f"{name}.json").read_text(encoding="utf-8")
    simulate(json.loads(text, parse_float=Decimal)["scenario"], tmp_path)
    assert first_difference(days / name, tmp_path) is None
