"""Replay pinned Days CPU fixtures; normal pytest needs no Rust checkout."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

REVISION = "9ff20eac16dcdf752510b05cbcf526684dc05146"
TCP_REVISION = "fa99eb32e57762c635f57904a269093d93f4fcbf"
HERE = Path(__file__).resolve().parent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days-root", type=Path, required=True)
    parser.add_argument("--case", choices=("fifo", "schedulers", "tcp"), default="fifo")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    helper = f"days_{args.case}"
    package = f"nspy-days-{args.case}"
    destination = args.output or HERE / f"{helper}.json"
    days_root = args.days_root.expanduser().resolve()
    revision = subprocess.check_output(
        ["git", "-C", str(days_root), "rev-parse", "HEAD"], text=True
    ).strip()
    expected = TCP_REVISION if args.case == "tcp" else REVISION
    if revision != expected:
        parser.error(f"Days revision must be {expected}; found {revision}")
    changes = subprocess.check_output(
        ["git", "-C", str(days_root), "status", "--porcelain", "--untracked-files=no"],
        text=True,
    )
    if changes:
        parser.error("Days tracked files must be clean for pinned reference replay")

    # A temporary path-dependency manifest keeps build output out of both source
    # trees. The checked-in helper lock pins its transitive dependencies. Only
    # our small helper is copied, never Days sources.
    with tempfile.TemporaryDirectory(prefix=f"{package}-") as directory:
        scratch = Path(directory)
        executor_path = json.dumps(str(days_root / "executor"))
        (scratch / "Cargo.toml").write_text(
            f'[package]\nname = "{package}"\nversion = "0.1.0"\n'
            f'edition = "2021"\n\n[[bin]]\nname = "{package}"\n'
            f'path = "{helper}.rs"\n\n[dependencies]\n'
            f"days-executor = {{ path = {executor_path} }}\n",
            encoding="utf-8",
        )
        shutil.copyfile(HERE / f"{helper}.rs", scratch / f"{helper}.rs")
        shutil.copyfile(HERE / f"{helper}.Cargo.lock", scratch / "Cargo.lock")
        output = subprocess.check_output(
            [
                "cargo",
                "run",
                "--locked",
                "--quiet",
                "--manifest-path",
                str(scratch / "Cargo.toml"),
                "--target-dir",
                str(scratch / "target"),
            ],
            text=True,
        )
    fixture = json.loads(output)
    fixture["reference"]["regeneration_command"] = (
        "uv run --locked python tests/reference/regenerate_days_fifo.py "
        + (f"--case {args.case} " if args.case != "fifo" else "")
        + "--days-root /path/to/days"
    )
    fixture["reference"]["helper_lock_sha256"] = hashlib.sha256(
        (HERE / f"{helper}.Cargo.lock").read_bytes()
    ).hexdigest()
    fixture["reference"]["helper_source_sha256"] = hashlib.sha256(
        (HERE / f"{helper}.rs").read_bytes()
    ).hexdigest()
    fixture["reference"]["rustc"] = subprocess.check_output(
        ["rustc", "--version"], text=True
    ).strip()
    destination.write_text(json.dumps(fixture, indent=2) + "\n", encoding="utf-8")
    print(f"Recorded actual Days CPU {args.case} observations in {destination}")


if __name__ == "__main__":
    main()
