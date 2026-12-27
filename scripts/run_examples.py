"""Run all examples headlessly, several at the same time.

"Headlessly" means without opening a window. CI runs this script to see that
every example still works:

    uv run --locked python scripts/run_examples.py

It runs each file in `examples/` and `examples/collectives/`, so a new example
needs no entry here. If a docstring shows the output of its program, below a line
"Output:", the program must still print that. An example that fails, takes longer
than 90 seconds or prints something else makes the script fail, after the others
have run. The programs in `examples/real_traffic/` need each other, and those in
`examples/benchmarks/` take long, so both are left out.
"""

import ast
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
TIMEOUT = 90  # seconds


def stated_output(path: Path) -> str | None:
    """Return the output that an example's docstring shows, if it shows one."""
    docstring = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8"))) or ""
    _, found, rest = docstring.partition("\nOutput:\n")
    if not found:
        return None

    # The output is the indented block that follows, up to the next paragraph
    # that starts with the command to run.
    return rest.partition("\n    uv run ")[0]


def words(text: str) -> list[list[str]]:
    """Split text into the words of each line, to compare it without spacing."""
    return [line.split() for line in text.splitlines() if line.strip()]


def run(path: Path) -> tuple[bool, str]:
    """Run one example in its own process. Return whether it passed, and a report."""
    name = path.relative_to(ROOT / "examples").as_posix()
    start = perf_counter()

    # The same Python as this script, so the same installed packages. The "Agg"
    # backend makes matplotlib draw in memory, so no window opens.
    try:
        result = subprocess.run(
            [sys.executable, str(path)],
            cwd=ROOT,
            env={**os.environ, "MPLBACKEND": "Agg", "PYTHONIOENCODING": "utf-8"},
            capture_output=True,
            encoding="utf-8",
            timeout=TIMEOUT,
            check=False,  # looked at below
        )
    except subprocess.TimeoutExpired:
        return False, f"{name}: took longer than {TIMEOUT} seconds"

    # Show the example's own messages when a failure needs diagnosis.
    if result.returncode != 0:
        return False, f"{name}: failed\n{result.stdout[-2000:]}{result.stderr}"

    stated = stated_output(path)
    if stated is not None and words(stated) != words(result.stdout):
        return False, f"{name}: prints something else than its docstring says\n{result.stdout}"

    return True, f"{name}: passed ({perf_counter() - start:.2f}s)"


def main() -> int:
    """Run the examples, one per processor core at a time. Return the exit code."""
    examples = ROOT / "examples"
    paths = sorted([*examples.glob("*.py"), *examples.glob("collectives/*.py")])

    # The work is done in the other processes, so threads are enough here.
    passed = True
    with ThreadPoolExecutor(os.process_cpu_count()) as pool:
        for success, report in pool.map(run, paths):
            print(report, file=sys.stdout if success else sys.stderr, flush=True)
            passed = passed and success

    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
