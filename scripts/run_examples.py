"""Run the finite examples headlessly.

"Finite" examples end by themselves, and "headlessly" means without opening a
window. CI runs this script to see that they still work:

    uv run --locked python scripts/run_examples.py

The first example that fails or takes longer than 90 seconds ends the run.
"""

import os
import subprocess
import sys
from pathlib import Path
from time import perf_counter

# File names in examples/, run in this order.
EXAMPLES = (
    "basic.py",
    "parallel_sweep.py",
    "tcp.py",
    "roce.py",
    "allreduce.py",
    "fattree.py",
    "composed_network.py",
)


def main() -> int:
    """Run each example in its own process. Return the exit code, 0 or 1."""
    root = Path(__file__).resolve().parents[1]

    # The "Agg" backend makes matplotlib draw in memory, so no window opens.
    environment = {**os.environ, "MPLBACKEND": "Agg"}

    for name in EXAMPLES:
        start = perf_counter()

        # The same Python as this script, so the same installed packages. The
        # output is held back, and `check` turns a failed run into an exception.
        try:
            subprocess.run(
                [sys.executable, str(root / "examples" / name)],
                cwd=root,
                env=environment,
                capture_output=True,
                timeout=90,
                check=True,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            # Preserve the example's output when a failure needs diagnosis.
            for output in (error.stdout, error.stderr):
                if output is not None:
                    sys.stderr.buffer.write(output)
            print(f"{name}: {error}", file=sys.stderr)
            return 1

        print(f"{name}: passed ({perf_counter() - start:.2f}s)", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
