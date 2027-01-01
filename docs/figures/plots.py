"""The plots in the documentation of ns.py, each drawn from a real run.

    uv run python docs/figures/plots.py [name ...]

A plot takes its program from the page that shows it, or from `examples/`, runs it, and
draws what the program recorded. So the numbers of a figure are those of its page. See
../README.md.
"""

import contextlib
import io
import math
import re
import runpy
import sys
from pathlib import Path

from plot import Canvas

ROOT = Path(__file__).resolve().parents[2]
PAGES = ROOT / "docs/content/docs"


def watch(env, *values):
    """Run to the end. Return, for each function in `values`, its value after every event
    as pairs (microseconds, value)."""
    curves = [[(0, value())] for value in values]
    while env.peek() != math.inf:
        env.step()
        for curve, value in zip(curves, values, strict=True):
            curve.append((env.now * 1e6, value()))
    return curves


def program(page, title, changes=()):
    """Run a program of a page and return its names. Each change is (old text, new text)."""
    text = (PAGES / f"{page}.mdx").read_text()
    found = re.search(
        rf'^```python title="{re.escape(title)}"[^\n]*\n(.*?)^```', text, re.MULTILINE | re.DOTALL
    )
    code = found[1]
    for old, new in changes:
        assert old in code, f"{title} on {page} has no {old!r}"
        code = code.replace(old, new)
    names = {"__name__": "__main__", "watch": watch}
    with contextlib.redirect_stdout(io.StringIO()):
        exec(compile(code, title, "exec"), names)  # noqa: S102, a program of our own page
    return names


def example(name):
    """The names of a program in examples/, without running its main function."""
    return runpy.run_path(str(ROOT / f"examples/{name}.py"), run_name="example")


def ecn_run(c):
    """Bytes that wait at the port, and what became of each packet on arrival."""
    run = program(
        "queues/ecn",
        "marking.py",
        [("env.run()", "curve = watch(env, lambda: queue.byte_size(0) / 1000)[0]")],
    )
    a = c.axes(
        56, 50, 634, 300, (0, 19), (0, 10), range(0, 19, 2), range(0, 11, 2), "time (µs)",
        "bytes waiting (kB)",
    )  # fmt: skip
    a.level(8, "capacity", "dropped")
    a.level(6, "kmax", "marked")
    a.level(2, "kmin", "quiet")
    a.line(run["curve"], "queue", steps=True)
    for fate, role in (("-", "flow1"), ("mark", "marked")):
        a.dots([(t * 1e6, d / 1000) for t, d, f in run["log"].arrivals if f == fate], role)
    a.crosses([(t * 1e6, d / 1000) for t, d, f in run["log"].arrivals if f == "drop"])


def ecn_ramp(c):
    """The share of 2000 seeds that marks a packet, and the formula."""
    names = example("ecn")
    runs = [names["marks"](names["ECNRamp"](2000, 8000, 0.5, 20_000, seed=s)) for s in range(2000)]
    share = [(n + 1, sum(run[n] for run in runs) / len(runs)) for n in range(10)]
    a = c.axes(
        56, 50, 634, 260, (0, 10.4), (0, 1.08), range(0, 11, 2), (0, 0.5, 1),
        "depth on arrival (kB)", "share of packets with a mark",
    )  # fmt: skip
    a.line([(0, 0), (2, 0), (8, 0.5)], "marked")
    a.line([(8, 0.5), (8, 1)], "marked", width=2, dashed=True)
    a.line([(8, 1), (10.4, 1)], "marked")
    a.dots(share, "marked", 7)
    a.label(2, 0, "kmin", "quiet", "middle", dy=-20)
    a.label(8, 0.5, "pmax at kmax", "quiet", dx=14, dy=-20)


# The function that draws, and the height.
PLOTS = {
    "ecn-run": (ecn_run, 420),
    "ecn-ramp": (ecn_ramp, 380),
}

if __name__ == "__main__":
    for name in sys.argv[1:] or PLOTS:
        draw, height = PLOTS[name]
        canvas = Canvas(height)
        draw(canvas)
        canvas.save(name)
        print(name)
