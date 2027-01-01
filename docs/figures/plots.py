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
import tempfile
from pathlib import Path

from plot import Canvas

ROOT = Path(__file__).resolve().parents[2]
PAGES = ROOT / "docs/content/docs"


def watch(env, *values, until=math.inf):
    """Run to the end, or to a time in seconds. Return, for each function in `values`, its value after every event
    as pairs (microseconds, value)."""
    curves = [[(0, value())] for value in values]
    while env.peek() < until:
        env.step()
        for curve, value in zip(curves, values, strict=True):
            curve.append((env.now * 1e6, value()))
    return curves


def program(page, title, changes=()):
    """Run a program of a page in an empty folder, and return its names. Each change is
    (old text, new text)."""
    text = (PAGES / f"{page}.mdx").read_text()
    found = re.search(
        rf'^```python title="{re.escape(title)}"[^\n]*\n(.*?)^```', text, re.MULTILINE | re.DOTALL
    )
    assert found, f"{page} has no program {title}"
    code = found[1]
    for old, new in changes:
        assert old in code, f"{title} on {page} has no {old!r}"
        code = code.replace(old, new)
    names = {"__name__": "__main__", "watch": watch}
    with (
        contextlib.redirect_stdout(io.StringIO()),
        tempfile.TemporaryDirectory() as folder,
        contextlib.chdir(folder),
    ):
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
    runs = [names["marks"](names["ECNRamp"](2000, 6000, 0.5, 8000, seed=s)) for s in range(2000)]
    share = [(n + 1, sum(run[n] for run in runs) / len(runs)) for n in range(8)]
    a = c.axes(
        56, 50, 634, 260, (0, 8.4), (0, 1.08), range(0, 9, 2), (0, 0.5, 1),
        "depth on arrival (kB)", "share of packets with a mark",
    )  # fmt: skip
    a.line([(0, 0), (2, 0), (6, 0.5)], "marked")
    a.line([(6, 0.5), (6, 1)], "marked", width=2, dashed=True)
    a.line([(6, 1), (8.4, 1)], "marked")
    a.dots(share, "marked", 7)
    a.label(2, 0, "kmin", "quiet", "middle", dy=-20)
    a.label(6, 0.5, "pmax at kmax", "quiet", dx=14, dy=-20)


def row(c, a, y, packets, role, height=30):
    """Packets on a line of time: pairs of start and end, as boxes around the height y."""
    for start, end in packets:
        x1, x2 = a.x(start), a.x(end)
        c.rect(x1, y - height / 2, max(x2 - x1, 3), height, role)


def sources(c):
    """Every packet of the four sources, at the time when it is sent."""
    run = program("building/sources", "four_sources.py")
    a = c.axes(
        110, 10, 566, 220, (0, 100), (0, 1), range(0, 101, 20), (), "time (ms)", grid=False
    )  # fmt: skip
    roles = ("flow1", "flow2", "flow3", "flow4")
    for k, ((name, sink), role) in enumerate(zip(run["sinks"].items(), roles, strict=True)):
        y = 36 + k * 52
        c.text(0, y, name, align="start")
        c.add("line", x1=110, x2=676, y1=y + 18, y2=y + 18, stroke="[grid]", stroke_width=2)
        for time, size in zip(sink.arrivals[0], sink.packet_sizes[0], strict=True):
            h = 34 * size / 1000
            c.rect(a.x(time * 1e3) - 2, y + 18 - h, 5, h, role)


def monitors(c):
    """The packets at the output, and the samples of both monitors."""
    run = program(
        "building/monitors",
        "monitors.py",
        [
            (
                "env.run(until=4.75)",
                "curve = watch(env, lambda: switch.egress_ports[0].packet_count, until=4.75)[0]",
            )
        ],
    )
    a = c.axes(
        40, 50, 650, 260, (0, 4.8), (0, 4.4), range(5), range(5), "time (s)", "packets at the output"
    )  # fmt: skip
    curve = [(time / 1e6, value) for time, value in run["curve"]]
    a.line([(0, 4), *curve[1:]], "queue", steps=True)
    times = [0.5 * (k + 1) for k in range(len(run["resident"].sizes))]
    a.dots(zip(times, run["resident"].sizes, strict=True), "flow1", 8)
    a.dots(zip(times, run["waiting"].sizes[0], strict=True), "flow2", 8)
    a.label(1.2, 3, "PortMonitor: all that have a place", "flow1", dy=-20, dx=70)
    a.label(0.1, 0.5, "ServerMonitor: those that wait", "flow2")


def shared_places(c):
    """The packets in both stages, without and with one buffer."""
    for shared, top, height, most in ((False, 50, 190, 11), (True, 340, 124, 7)):
        a = c.axes(
            40, top, 650, height, (0, 12.4), (0, most), range(0, 13, 2) if shared else (),
            range(0, most, 4 if shared else 2), "time (ms)" if shared else "",
            f"packets in the chain, {'one buffer' if shared else 'two stages'}",
        )  # fmt: skip
        run = program(
            "building/shared-buffers",
            "shared.py",
            [
                ("    env.run()\n", "    return env, port, server\n"),
                ("run(shared=False)\nrun(shared=True)\n", ""),
            ],
        )
        env, port, server = run["run"](shared)
        held, lost = watch(
            env,
            lambda s=server: s.total_packets() + (s.packet_in_service() is not None),
            lambda p=port: p.packets_dropped,
        )
        settled = dict(held)  # the last value of each instant
        points = [(time / 1e3, value) for time, value in settled.items()]
        a.level(4, "4 places", "quiet")
        a.line(points, "queue", steps=True, fill="queue.pale")
        drops = 0
        for time, value in lost:
            a.crosses([(time / 1e3, 5 + k) for k in range(value - drops)])
            drops = value
        if shared:
            a.label(2.9, 5.5, f"{drops} packets dropped", "dropped")
        else:
            a.label(5.3, 8.9, "nothing dropped, no limit")


def own_scheduler(c):
    """Four packets in the order of arrival, and the shortest first."""
    names = example("own_scheduler")
    a = c.axes(
        6, 10, 684, 150, (0, 3.15), (0, 1), (0, 1, 2, 3), (), "time (ms)", grid=False
    )  # fmt: skip
    role = {1500: "flow1", 500: "flow2", 1000: "flow3", 100: "flow4"}
    rows = (("in the order of arrival", "FIFOServer"), ("shortest first", "ShortestFirst"))
    for k, (title, name) in enumerate(rows):
        env = names["simpy"].Environment()
        server = names[name](env, 8e6)
        server.out = sink = names["PacketSink"](env)
        for number, size in enumerate(role):
            server.put(names["Packet"](0, size, number))
        env.run()
        ends = [time * 1e3 for time in sink.arrivals[0]]
        y = 50 + k * 76
        average = sum(ends) / len(ends)
        c.text(0, y - 32, f"{title}: {average:.2f} ms on average", align="start")
        for end, size in zip(ends, sink.packet_sizes[0], strict=True):
            row(c, a, y, [(end - size * 8e-3 / 8, end)], role[size], 34)
            if size > 100:
                c.text(a.x(end - size / 2000), y, str(size))


# The function that draws, and the height.
PLOTS = {
    "sources": (sources, 300),
    "monitors": (monitors, 380),
    "shared-places": (shared_places, 530),
    "own-scheduler": (own_scheduler, 230),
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
