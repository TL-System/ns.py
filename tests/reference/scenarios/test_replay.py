"""The recorded packets of each scenario must come out again, byte for byte."""

from pathlib import Path

import pytest

from scripts.compare_days import first_difference
from tests.reference.scenarios.replay import FOLDER, NAMES, flow_seeds, load, simulate


@pytest.mark.parametrize("name", NAMES)
def test_the_recorded_packets_come_out_again(name: str, tmp_path: Path) -> None:
    simulate(load(name), tmp_path, flow_seeds(name))
    assert first_difference(FOLDER / name, tmp_path) is None
