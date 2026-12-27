"""Extract both ends of each transfer from Days' collective.csv.

From the repository root with the pinned binary in scripts.days_reference,
regenerate tests/reference/days/nvlink_times.csv with

    export UV_CACHE_DIR=/tmp/uv-cache-ns TMPDIR=/tmp
    ulimit -v 8000000
    uv run --locked python -m tests.collectives.nvlink_reference
"""

import csv
import json
import subprocess
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.days_reference import BINARY, FIXTURES, PACKET_FILES, rows, scenarios


def times(out: Path) -> dict[int, tuple[int, int, int]]:
    """Index (release, sender completion, last byte) by Days flow ID."""
    starts, sent, received = {}, {}, {}
    for row in rows(out, "collective"):
        now, fid = int(row["time_ns"]), int(row["flow_id"])
        if row["activated"] == "1" and row["stage_kind"] != "compute":
            starts[fid] = now
            # Some NVLS contributions have no local successor to record the send.
            if row["stage_kind"] == "notify":
                sent[fid] = int(row["after_next_time_ns"])
                received[fid] = now + int(row["duration_ns"])
        if row["cause_kind"] in ("tcp", "roce"):
            before = int(row["cause_flow_id"])
            if row["cause"] == "local_completion":
                sent[before] = now
            elif int(row["arrival_bytes"]):
                received[before] = now
    return {i: (start, sent[i], received[i]) for i, start in starts.items()}


def main() -> None:
    cases = scenarios()
    records = []
    with TemporaryDirectory() as tmp:
        for name in ("nvlink", "nvls", "hierarchical"):
            fixture = json.loads((FIXTURES / f"{name}.json").read_text())
            assert tomllib.loads(cases[name]) == fixture["scenario"]
            source, out = Path(tmp) / "case.toml", Path(tmp) / name
            source.write_text(cases[name])
            subprocess.run(
                [
                    "timeout",
                    "60",
                    BINARY,
                    source,
                    "--engine",
                    "scalar",
                    "--observe",
                    "full",
                    "--output",
                    out,
                    "--quiet",
                ],
                check=True,
            )
            summary = json.loads((out / "summary.json").read_text())
            assert summary["git_revision"] == fixture["days_commit"]
            for file in PACKET_FILES:
                assert (out / file).read_bytes() == (FIXTURES / name / file).read_bytes()
            records.extend((name, fid, *record) for fid, record in times(out).items())
    with (FIXTURES / "nvlink_times.csv").open("w", newline="") as file_out:
        writer = csv.writer(file_out, lineterminator="\n")
        writer.writerow(["case", "flow_id", "start_ns", "send_ns", "receive_ns"])
        writer.writerows(records)


if __name__ == "__main__":
    main()
