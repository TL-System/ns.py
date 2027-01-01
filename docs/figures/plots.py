"""The plots in the documentation of ns.py, each drawn from a real run.

    uv run python docs/figures/plots.py [name ...]

A plot takes its program from the page that shows it, or from `examples/`, runs it, and
draws what the program recorded. So the numbers of a figure are those of its page. See
../README.md.
"""

import contextlib
import io
import itertools
import math
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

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
    code = changed(found[1], changes, f"{title} on {page}")
    names = {"__name__": "__main__", "watch": watch}
    with (
        contextlib.redirect_stdout(io.StringIO()),
        tempfile.TemporaryDirectory() as folder,
        contextlib.chdir(folder),
    ):
        exec(code, names)  # noqa: S102, a program of our own page
    return names


def changed(code, changes, title):
    """The code with each (old text, new text) replaced."""
    for old, new in changes:
        assert old in code, f"{title} has no {old!r}"
        code = code.replace(old, new)
    return compile(code, title, "exec")


def example(name, changes=()):
    """The names of a program in examples/, without running its main function."""
    names = {"__name__": "example", "__file__": str(ROOT / f"examples/{name}.py")}
    exec(changed(Path(names["__file__"]).read_text(), changes, name), names)  # noqa: S102
    return names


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
        a.dots(
            [(t * 1e6, d / 1000) for t, d, f in run["log"].arrivals if f == fate],
            role,
            name=f"mark {fate}".replace("mark -", "no mark").replace("mark mark", "mark"),
        )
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
            c.note("", "bar", name, time * 1e3, size)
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
    a.dots(zip(times, run["resident"].sizes, strict=True), "flow1", 8, "PortMonitor")
    a.dots(zip(times, run["waiting"].sizes[0], strict=True), "flow2", 8, "ServerMonitor")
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
            c.note(title, "box", role[size], end - size / 1000, k, end, size)
            if size > 100:
                c.text(a.x(end - size / 2000), y, str(size))


def schedulers(c):
    """Eight packets on the link, in the order of each discipline."""
    run = program(
        "queues/schedulers",
        "disciplines.py",
        [
            ("def run(", "found = {}\n\n\ndef run("),
            ('print(f"{name:13}{order.classes}")', "found[name] = order.classes"),
        ],
    )
    a = c.axes(
        130, 0, 546, 270, (0, 8), (0, 1), range(9), (), "time (s)", grid=False
    )  # fmt: skip
    for k, (name, classes) in enumerate(run["found"].items()):
        y = 24 + k * 44
        c.text(0, y, {"VirtualClock": "Virtual Clock"}.get(name, name), align="start")
        for i, number in enumerate(classes):
            c.rect(a.x(i) + 1, y - 16, a.x(1) - a.x(0) - 2, 32, f"flow{int(number) + 1}")
            c.text(a.x(i + 0.5), y, number)
            c.note("", "box", f"class {number}", i, name, i + 1, number)


def red(c):
    """The queue of a RED port, its average, both thresholds, and every drop."""
    run = program("queues/red", "red.py", [("env.run()", "")])
    env, port = run["env"], run["port"]
    held, average, lost = watch(
        env,
        lambda: port.packet_count,
        lambda: port.average_queue_size,
        lambda: port.packets_dropped,
    )
    a = c.axes(
        40, 50, 640, 300, (0, 100), (0, 19), range(0, 101, 20), range(0, 19, 5), "time (s)", "packets"
    )  # fmt: skip
    a.level(15, "max_threshold", "quiet")
    a.level(5, "min_threshold", "quiet")
    a.line([(time / 1e6, value) for time, value in held], "queue", steps=True, width=2)
    a.line([(time / 1e6, value) for time, value in average], "flow1", steps=True, name="average")
    drops = 0
    for time, value in lost:
        if value > drops:
            a.crosses([(time / 1e6, 17.6)], 5)
        drops = value
    a.label(63, 17.6, "dropped", "dropped")
    a.label(70, 8.5, "queue", "queue")
    a.label(75, 12.9, "average", "flow1")


def group_shares(c):
    """The throughput of four flows, with one level of schedulers and with two."""
    names = example("two_level_shares")
    left, scale = 112, 578 / 12
    runs = {"one level": names["run"](1), "two levels": names["run"](2, credits=4)}
    for half, title in enumerate(("all four send", "video a has stopped")):
        top = half * 176
        c.text(0, top + 12, f"{title}: Mbit/s of each flow", align="start")
        for k, (name, rates) in enumerate(runs.items()):
            y, x = top + 34 + k * 60, left
            c.text(0, y + 26, name, align="start")
            for i, (flow, rate) in enumerate(rates.items()):
                w = rate[half] * scale
                c.note(title, "bar", flow, rate[half], name)
                if w >= 1:
                    c.rect(x, y, w, 52, f"flow{i + 1}")
                    c.text(x + w / 2, y + 26, f"{flow}\n{rate[half]:.0f}")
                x += w


def incast(c):
    """The queue in front of the receiver, for each of the four ways."""
    names = example("incast_side_by_side")
    colours = {"PFC": "paused", "credits": "flow3", "trimming": "flow1", "dropping": "dropped"}
    a = c.axes(
        50, 50, 620, 290, (0, 0.2), (0, 420), (0, 0.05, 0.1, 0.15, 0.2), range(0, 401, 100),
        "time (ms)", "bytes in the queue (kB)",
    )  # fmt: skip
    for name, colour in colours.items():
        _, _, held = names["run"](names["WAYS"][name])
        points = {}
        for time, size in held:
            if time <= 0.2e-3:
                points[round(time * 1e3, 4)] = size / 1e3
        a.line(list(points.items()), colour, steps=True, width=2, name=name)
    a.label(0.062, 400, "PFC", "paused")
    a.label(0.006, 145, "credits", "flow3")
    a.label(0.141, 66, "trimming", "flow1")
    a.label(0.027, 24, "dropping: done at 6 ms", "dropped")


def network(c, places, edges, paths=(), size=20, link="link", names=True):
    """Draw a graph. `places` has for each node x, y and a role, and `paths` pairs of a
    list of nodes and a colour. Paths on the same link lie beside each other."""
    for u, v in edges:
        (x1, y1, _), (x2, y2, _) = places[u], places[v]
        c.add("line", x1=x1, y1=y1, x2=x2, y2=y2, stroke=f"[{link}]", stroke_width=2)
    used = {}
    for path, _ in paths:
        for hop in itertools.pairwise(path):
            used[frozenset(hop)] = used.get(frozenset(hop), 0) + 1
    drawn = {}
    for path, colour in paths:
        for u, v in itertools.pairwise(path):
            key = frozenset((u, v))
            k = drawn[key] = drawn.get(key, -1) + 1
            shift = (k - (used[key] - 1) / 2) * 7
            (x1, y1, _), (x2, y2, _) = places[u], places[v]
            if (x1, y1) > (x2, y2):
                x1, y1, x2, y2 = x2, y2, x1, y1
            length = math.hypot(x2 - x1, y2 - y1)
            dx, dy = -(y2 - y1) / length * shift, (x2 - x1) / length * shift
            c.add(
                "line", x1=x1 + dx, y1=y1 + dy, x2=x2 + dx, y2=y2 + dy,
                stroke=f"[{colour}]", stroke_width=5, stroke_linecap="round",
            )  # fmt: skip
    for node, (x, y, role) in places.items():
        w = size * (1.5 if names else 1)
        if role == "host":
            c.add(
                "circle", cx=x, cy=y, r=size / 2 + (5 if names else 0), fill="[host.fill]",
                stroke="[host.line]", stroke_width=1.5,
            )  # fmt: skip
        else:
            c.add(
                "rect", x=x - w / 2, y=y - w / 2, width=w, height=w, rx=4,
                fill=f"[{role}.fill]", stroke=f"[{role}.line]", stroke_width=1.5,
            )  # fmt: skip
        if names:
            c.text(x, y, str(node))


def spread(nodes: Any, x1, x2, y, role="switch"):
    """Places for nodes in a row."""
    found: dict[Any, tuple[float, float, str]]
    step = (x2 - x1) / max(len(nodes) - 1, 1)
    found = {node: (x1 + i * step, y, role) for i, node in enumerate(nodes)}
    return found


def topologies(c):
    """The graphs of five builders."""
    from ns.topos import dragonfly, fattree, leaf_spine, rail, torus

    def layer(graph, *names):
        return [node for node, found in graph.nodes(data="layer") if found in names]

    def hosts(graph):
        return [node for node, found in graph.nodes(data="type") if found == "host"]

    graph = fattree.build(4)
    c.text(0, 10, "fat tree", align="start")
    places = spread(layer(graph, "core"), 130, 560, 44)
    places |= spread(layer(graph, "aggregation"), 30, 660, 104)
    places |= spread(layer(graph, "edge"), 30, 660, 164)
    places |= spread(hosts(graph), 12, 678, 214, "host")
    network(c, places, graph.edges, size=16, names=False)

    graph = leaf_spine.build(leaves=4, spines=2, hosts_per_leaf=2)
    c.text(0, 256, "leaf-spine", align="start")
    places = spread(layer(graph, "spine"), 100, 210, 290)
    places |= spread(layer(graph, "leaf"), 25, 285, 350)
    places |= spread(hosts(graph), 10, 300, 400, "host")
    network(c, places, graph.edges, size=16, names=False)

    graph = rail.build(gpus=8, gpus_per_server=4, nics_per_asw=2, psws=2)
    c.text(370, 256, "rails", align="start")
    places = spread(layer(graph, "spine"), 470, 590, 290)
    places |= spread(layer(graph, "rail"), 395, 665, 350)
    places |= spread(hosts(graph), 384, 676, 400, "host")
    for x in (372, 539):
        c.add(
            "rect", x=x, y=386, width=149, height=28, rx=8, fill="none", stroke="[quiet]",
            stroke_dasharray="5 4",
        )  # fmt: skip
    network(c, places, graph.edges, size=16, names=False)

    graph = torus.build(dim=2, n=4)
    c.text(0, 448, "torus", align="start")
    places = {}
    for node in layer(graph, "router"):
        places[node] = (50 + (node // 4) * 66, 488 + (node % 4) * 52, "switch")
    near = []
    for u, v in graph.edges:
        if u in places and v in places:
            (x1, y1, _), (x2, y2, _) = places[u], places[v]
            if abs(x1 - x2) + abs(y1 - y2) < 70:
                near.append((u, v))
            else:  # A link around the edge: one stub at each end.
                for x, y, dx, dy in (
                    (x1, y1, (x1 > x2) - (x1 < x2), (y1 > y2) - (y1 < y2)),
                    (x2, y2, (x2 > x1) - (x2 < x1), (y2 > y1) - (y2 < y1)),
                ):
                    c.add(
                        "line", x1=x, y1=y, x2=x + 26 * dx, y2=y + 22 * dy, stroke="[link]",
                        stroke_width=2, stroke_dasharray="4 3",
                    )  # fmt: skip
    network(c, places, near, size=16, names=False)

    graph = dragonfly.build(routers_per_group=4, global_ports_per_router=1, hosts_per_router=1)
    c.text(370, 448, "Dragonfly", align="start")
    places = {}
    for node, group in graph.nodes(data="group"):
        if node in hosts(graph):
            continue
        angle = 2 * math.pi * (group / 5 - 0.25)
        x, y = 530 + 86 * math.cos(angle), 572 + 74 * math.sin(angle)
        turn = angle + math.pi / 4 + (node % 4) * math.pi / 2
        places[node] = (x + 18 * math.cos(turn), y + 18 * math.sin(turn), f"flow{group % 4 + 1}")
        if group == 4:
            places[node] = (*places[node][:2], "switch")
    edges = [(u, v) for u, v in graph.edges if u in places and v in places]
    network(c, places, edges, size=12, names=False)


def choices(c):
    """Who chooses the path: a hash for each flow, the sender for each packet, or each switch."""
    for k, (title, picks) in enumerate(
        (("once for a flow", (1, 1, 1, 1)), ("for each packet", (0, 1, 2, 3)),
         ("at each switch", (0, 2, 3, 2)))
    ):  # fmt: skip
        x = k * 240
        c.text(x + 105, 12, title)
        places: dict[Any, tuple[int, int, str]]
        places = {"a": (x + 12, 140, "host"), "b": (x + 198, 140, "host")}
        places |= {"u": (x + 44, 140, "switch"), "v": (x + 166, 140, "switch")}
        for s in range(4):
            places[s] = (x + 105, 53 + s * 58, "switch")
        edges = [("a", "u"), ("v", "b")] + [(s, w) for s in range(4) for w in "uv"]
        paths = [(["u", s, "v"], "flow1") for s in dict.fromkeys(picks)]
        network(c, places, edges, paths, size=22, names=False)
        for s in range(4):
            y = places[s][1]
            c.rect(x + 61, y - 15, 88, 30, "switch")
            packets = ["flow2"] * (2 if s == 1 else 0) + ["flow1"] * picks.count(s)
            for i, role in enumerate(packets):
                c.rect(x + 132 - i * 14, y - 9, 12, 18, role)


def ecmp_paths(c):
    """Four flows over four spines, as the hash of seed 0 deals them."""
    from ns.topos import leaf_spine
    from ns.topos.routing import all_shortest_paths, ecmp

    graph = leaf_spine.build(leaves=2, spines=4, hosts_per_leaf=4)
    places = spread(range(4), 120, 570, 20) | spread([4, 5], 180, 510, 130)
    places |= spread(range(6, 10), 45, 315, 220, "host")
    places |= spread(range(10, 14), 375, 645, 220, "host")
    paths = [(ecmp(all_shortest_paths(graph, 6 + k, 10 + k), k), f"flow{k + 1}") for k in range(4)]
    network(c, places, graph.edges, paths)


def rail_paths(c):
    """Two messages from GPU 1 to GPU 2, and the way of their ACKs."""
    run = program("routing/rail-ecmp", "rail_replies.py")
    router = run["rail"].ECMP(run["graph"])
    (first, reply), (second, _) = router.routes(1, 2), router.routes(1, 2)
    places = spread([8, 9], 220, 470, 20) | spread([6, 7], 220, 470, 130)
    places |= {0: (150, 220, "host"), 2: (290, 220, "host"), 1: (400, 220, "host")}
    places |= {3: (540, 220, "host")}
    paths = [(first, "flow1"), (second, "flow2"), (reply, "ack")]
    network(c, places, run["graph"].edges, paths)
    c.text(0, 40, "message 1", "flow1", align="start")
    c.text(0, 70, "message 2", "flow2", align="start")
    c.text(0, 100, "all ACKs", "ack", align="start")
    c.text(520, 20, "spines", "quiet", align="start")
    c.text(520, 130, "rail switches", "quiet", align="start")
    c.text(580, 220, "GPUs", "quiet", align="start")


def spraying(c):
    """Eight packets over four core switches, in each mode."""
    run = program(
        "routing/spraying",
        "spray.py",
        [
            ("feedback = {", "found = {}\nfeedback = {"),
            ("    print(policy, data, replies)", "    found[policy] = data"),
        ],
    )
    for k in range(4):
        c.text(190 + k * 134, 14, f"core {k}", align="middle")
    c.text(190 + 134, 40, "marks", "marked")
    for row, (mode, counts) in enumerate(run["found"].items()):
        y = 76 + row * 46
        c.text(0, y, mode, align="start")
        for k, count in enumerate(counts):
            c.note(f"core {k}", "count", "marked" if k == 1 else "packets", count, mode)
            c.add(
                "line", x1=134 + k * 134, x2=246 + k * 134, y1=y + 14, y2=y + 14, stroke="[grid]",
                stroke_width=2,
            )  # fmt: skip
            for i in range(count):
                x = 136 + k * 134 + i * 14
                c.rect(x, y - 12, 11, 24, "flow1")
                if k == 1:
                    c.rect(x + 6, y - 12, 5, 24, "marked")


def backbone(c):
    """The map of Abilene, with two flows of the example."""
    names = example("internet_topology")
    graph = names["backbone"]()
    places = {}
    for city, found in graph.nodes(data=True):
        if found["type"] == "switch":
            x = 60 + (found["Longitude"] + 122.4) / (122.4 - 74) * 520
            places[city] = (x, 24 + (47.7 - found["Latitude"]) / 18 * 270, "switch")
    ways = (
        ["Seattle", "Denver", "Kansas City", "Indianapolis", "Atlanta"],
        ["Los Angeles", "Houston", "Atlanta", "Washington DC", "New York"],
    )
    edges = [(u, v) for u, v in graph.edges if u in places and v in places]
    network(
        c, places, edges, [(way, f"flow{k + 1}") for k, way in enumerate(ways)], 12, names=False
    )
    beside = {
        "Seattle": (14, -2, "start"), "Sunnyvale": (14, 18, "start"), "Denver": (4, 22, "start"),
        "Los Angeles": (-2, 22, "middle"), "Kansas City": (0, -27, "middle"),
        "Houston": (0, 22, "middle"), "Indianapolis": (-4, 24, "end"),
        "Chicago": (0, -18, "middle"), "Atlanta": (14, 12, "start"),
        "Washington DC": (12, 14, "start"), "New York": (0, -18, "middle"),
    }  # fmt: skip
    for city, (dx, dy, align) in beside.items():
        x, y, _ = places[city]
        c.text(x + dx, y + dy, city.replace(" DC", ""), "quiet", align=align, halo=True)


def routings(c):
    """The longest of the four queues toward the spines, under three routings."""
    names = example(
        "adaptive_routing",
        [
            ("env.run(until=env.all_of([sender.action for sender in senders]))",
             ("return env, [output for i, output in enumerate(net.switches[leaf].egress_ports) "
             "if i in uplinks], senders")),
        ],
    )  # fmt: skip
    a = c.axes(
        44, 50, 626, 260, (0, 170), (0, 80), range(0, 161, 40), range(0, 81, 20), "time (µs)",
        "longest queue toward a spine (kB)",
    )  # fmt: skip
    for mode, colour in (("ECMP", "flow2"), ("random", "flow1"), ("adaptive", "queue")):
        env, outputs, _ = names["run"](mode)
        held = watch(env, lambda o=outputs: max(x.byte_size for x in o), until=170e-6)[0]
        # The highest value of each half microsecond: the line has thousands of steps.
        points = {}
        for time, size in held:
            k = round(time * 2)
            points[k] = max(points.get(k, 0), size / 1e3)
        a.line([(k / 2, value) for k, value in sorted(points.items())], colour, width=2, name=mode)
    a.label(92, 67, "ECMP", "flow2")
    a.label(93, 20, "random spraying", "flow1")
    a.label(93, 7, "adaptive", "queue")


def thin(points, step):
    """One point for each step of time, the last one in it. The first and the last stay."""
    kept = {}
    for x, y in points:
        kept[int(x / step)] = (x, y)
    return [points[0], *kept.values()]


def tcp_windows(c):
    """The windows of Reno and CUBIC over three seconds."""
    names = example("tcp_side_by_side")
    for row, (name, colour) in enumerate((("Reno", "flow1"), ("CUBIC", "flow2"))):
        a = c.axes(
            44, 46 + row * 190, 640, 130, (0, 3), (0, 140), (0, 1, 2, 3) if row else (),
            (0, 60, 120), "time (s)" if row else "", f"{name}: window (packets)",
        )  # fmt: skip
        path = names["Path"](names["CONTROLS"][name]())
        cwnd = watch(path.env, lambda p=path: p.control.cwnd / 1000, until=3)[0]
        a.level(124, "path and queue are full", "quiet")
        a.line(
            thin([(time / 1e6, value) for time, value in cwnd], 0.004), colour, width=2, name=name
        )


def tcp_queues(c):
    """The queue under each of four congestion controls."""
    names = example("tcp_side_by_side")
    for row, (name, control) in enumerate(names["CONTROLS"].items()):
        last = row == 3
        a = c.axes(
            44, 46 + row * 126, 640, 76, (0, 3), (0, 66), (0, 1, 2, 3) if last else (), (0, 62),
            "time (s)" if last else "", f"{name}: packets in the queue",
        )  # fmt: skip
        path = names["Path"](control())
        held = watch(path.env, lambda p=path: p.queue.total_packets(), until=3)[0]
        points = {}
        for time, value in held:  # the most in each 5 ms
            k = int(time / 5e3)
            points[k] = max(points.get(k, 0), value)
        if name == "DCTCP":
            a.level(12, "marks from 12 on", "marked")
        a.line(
            [(k / 200, value) for k, value in points.items()], "queue", width=2, fill="queue.pale"
        )


def sack(c):
    """Every segment that both senders send, by its number, over time."""
    run = program(
        "transport/sack",
        "sack.py",
        [
            ("for sender_class, sink_class in", "sent = {}\n\nfor sender_class, sink_class in"),
            (
                "there, b, back, a\n",
                (
                    "there, b, back, a\n"
                    "    log = sent[sender_class.__name__] = []\n"
                    "    a.out = type('Tap', (), {'put': lambda self, packet, port=port, log=log, env=env: "
                    "(log.append((env.now * 1e3, packet.packet_id // 1000)), port.put(packet))[1]})()\n"
                ),
            ),
        ],
    )
    for k, (name, log) in enumerate(run["sent"].items()):
        a = c.axes(
            44 + k * 350, 50, 296, 260, (0, 24), (0, 205), (0, 10, 20), (0, 100, 200) if not k else (),
            "time (ms)", "segment" if not k else "",
        )  # fmt: skip
        seen, first, again = set(), [], []
        for time, number in log:
            (again if number in seen else first).append((time, number))
            seen.add(number)
        for points, role, size in ((first, "flow1.line", 4), (again, "marked.line", 7)):
            for time, number in points:
                c.note(name, "dot", "first" if points is first else "again", time, number)
                c.add(
                    "circle", cx=a.x(time), cy=a.y(number), r=size / 2, fill=f"[{role}]",
                )  # fmt: skip
        a.label(4, 194, "with SACK" if k else "without", dx=-20)
        if k:
            a.label(12, 60, "sent again", "marked", dx=-20)


def bbr(c):
    """Bytes in flight of a BBR flow, with its states."""
    run = program("transport/bbr", "bbr.py", [("env.run()\n", "")])
    a = c.axes(
        44, 50, 640, 260, (0, 460), (0, 33), range(0, 401, 100), (0, 11, 22), "time (ms)",
        "packets in flight",
    )  # fmt: skip
    rules = run["rules"]
    flight, state = watch(run["env"], lambda: rules.inflight / 1000, lambda: rules.state)
    bands, last = [], None
    for time, name in state:
        if name != last:
            bands.append([name, time / 1e3, None])
            last = name
        bands[-1][2] = time / 1e3
    shown = {"startup": "flow4", "drain": "flow3", "cruise": "flow1", "refill": "flow4"}
    shown |= {"up": "flow2", "down": "flow3"}
    for name, x1, x2 in bands:
        if name in shown and x2 - x1 > 5:
            a.band(x1, x2, shown[name], name)
            if x2 - x1 > 30:
                a.label((x1 + x2) / 2, 31, name, align="middle")
    a.level(11, "", "quiet")
    a.label(140, 8.6, "one BDP", "quiet")
    a.line(thin([(time / 1e3, value) for time, value in flight], 1), "flow1", width=3)


def dcqcn(c):
    """The rates of two DCQCN senders."""
    names = example("dcqcn", [("    env.run()\n", "    return env, senders\n")])
    with contextlib.redirect_stdout(io.StringIO()):
        env, senders = names["main"]()
        rates = watch(
            env, *(lambda s=s: None if s.snd_una == s.size else s.rate / 1e9 for s in senders),
            until=5.6e-3,
        )  # fmt: skip
    a = c.axes(
        44, 50, 640, 260, (0, 5.6), (0, 8.8), range(6), range(0, 9, 2), "time (ms)", "rate (Gbit/s)"
    )  # fmt: skip
    a.level(4, "half of the link", "quiet")
    for k, rate in enumerate(rates):
        points = [(time / 1e3, value) for time, value in rate if value is not None]
        a.line(
            thin(points, 0.005), f"flow{k + 1}", steps=True, width=3 if k else 8, name=f"flow {k}"
        )
    a.label(3.5, 7.0, "flow 0", "flow1")
    a.label(2.6, 2.6, "flow 1, done at 2.5 ms", "flow2")


def hpcc(c):
    """The queue with and without HPCC."""
    names = example("hpcc", [("    # Printed: the queue", "    return lengths\n    # Printed:")])
    a = c.axes(
        50, 50, 634, 260, (0, 600), (0, 800), range(0, 601, 100), range(0, 801, 200), "time (µs)",
        "packets in the queue",
    )  # fmt: skip
    for use, colour in ((False, "dropped"), (True, "queue")):
        lengths = names["run"](use)
        a.line(list(enumerate(lengths)), colour, width=3, name="HPCC" if use else "without")
    a.label(190, 640, "without HPCC", "dropped", "end")
    a.label(300, 60, "HPCC: 1 or 2 packets", "queue")


def swift(c):
    """The smoothed delay of a Swift flow and its target, above its window."""
    run = program(
        "transport/swift",
        "swift_delay.py",
        [
            ("for us in (", "for us in () and ("),
            ("\nenv.run()\n", ("\ndelay, window = watch(env, lambda: cc.smoothed_delay_ns, "
             "lambda: cc.cwnd, until=400e-6)\n")),
            ("assert sender", "assert 1 or sender"),
        ],
    )  # fmt: skip
    a = c.axes(44, 46, 640, 160, (0, 400), (0, 34), (), (0, 10, 20, 30), "", "smoothed delay (µs)")
    a.level(run["cc"].target_delay / 1e3, "target", "quiet")
    points = [(time, (value or 0) / 1e3) for time, value in run["delay"]]
    a.line(thin(points, 0.5), "flow1", steps=True)
    b = c.axes(
        44, 262, 640, 110, (0, 400), (0, 18), range(0, 401, 100), (0, 8, 16), "time (µs)",
        "window (packets)",
    )  # fmt: skip
    b.line(thin(run["window"], 0.5), "flow2", steps=True)


def plb(c):
    """Two flows on one way, and on two ways after one of them has changed its label."""
    for k, title in enumerate(("before", "after a new label")):
        x = k * 372
        c.text(x + 160, 12, title)
        places = {"a": (x + 14, 72, "host"), "b": (x + 14, 168, "host")}
        places |= {"edge": (x + 78, 120, "switch"), "far": (x + 240, 120, "switch")}
        places |= {"u1": (x + 160, 56, "switch"), "u2": (x + 160, 184, "switch")}
        places |= {"c": (x + 304, 72, "host"), "d": (x + 304, 168, "host")}
        edges = [("a", "edge"), ("b", "edge"), ("far", "c"), ("far", "d")]
        edges += [(u, v) for u in ("edge", "far") for v in ("u1", "u2")]
        paths = [(["a", "edge", "u1", "far", "c"], "flow1")]
        paths.append((["b", "edge", "u2" if k else "u1", "far", "d"], "flow2"))
        network(c, places, edges, paths, size=26, names=False)


def falcon(c):
    """What each reply of Falcon says about the 20 packets."""
    run = program(
        "transport/falcon",
        "falcon.py",
        [
            ("env.run()\n", "env.run()\n"),
            ("def replies(packet):\n", ("found = []\n\n\ndef replies(packet):\n"
             "    found.append((env.now * 1e6, packet.ack // 1000, packet.bitmap))\n")),
        ],
    )  # fmt: skip
    left, w = 104, 29
    for i in range(20):
        c.text(left + (i + 0.5) * w, 12, str(i), "quiet")
    for row, (time, base, bitmap) in enumerate(run["found"]):
        y = 30 + row * 40
        c.text(0, y + 15, f"{time:.1f} µs", align="start")
        top = base + bitmap.bit_length()
        for i in range(20):
            there = i < base or (bitmap >> (i - base)) & 1
            missing = not there and i < top
            role = "flow1" if there else "empty"
            c.note(
                "",
                "cell",
                "arrived" if there else "missing" if missing else "open",
                i,
                f"{time:.1f}",
            )
            c.rect(left + i * w + 1, y, w - 2, 30, role)
            if missing:
                for d in (1, -1):
                    c.add(
                        "line", x1=left + i * w + 8, x2=left + (i + 1) * w - 8, y1=y + 15 - 7 * d,
                        y2=y + 15 + 7 * d, stroke="[dropped]", stroke_width=3,
                    )  # fmt: skip


def nscc(c):
    """The windows of two NSCC senders, of which the second starts later."""
    run = program("transport/nscc", "nscc.py", [("for us in (50,", "for us in () and (50,")])
    env, windows = run["env"], run["windows"]
    first, second = watch(env, *(lambda cc=cc: cc.cwnd / 1e3 for cc in windows), until=400e-6)
    a = c.axes(
        44, 50, 640, 240, (0, 400), (0, 95), range(0, 401, 100), range(0, 81, 20), "time (µs)",
        "window (kB)",
    )  # fmt: skip
    a.level(29, "half of the path", "quiet")
    a.line(thin(first, 0.5), "flow1", steps=True, width=8, name="a")
    a.line(thin([(x, y) for x, y in second if x >= 100], 0.5), "flow2", steps=True, name="b")
    a.label(20, 78, "a alone", "flow1")
    a.label(104, 92, "b starts", "flow2", dx=4)


def own_control(c):
    """The windows of two congestion controls that share a link."""
    names = example("own_congestion_control")
    env, windows, _ = names["run"](names["Gentle"], names["TCPReno"])
    curves = watch(env, *(lambda cc=cc: cc.cwnd / 1000 for cc in windows), until=30)
    a = c.axes(
        44, 50, 640, 260, (0, 30), (0, 66), range(0, 31, 10), range(0, 61, 20), "time (s)",
        "window (packets)",
    )  # fmt: skip
    for curve, colour in zip(curves, ("flow1", "flow2"), strict=True):
        # Duplicate ACKs add to the window for a moment. The least value of each fifth of a
        # second leaves this out.
        least = {}
        for time, value in curve:
            least[int(time / 2e5)] = min(least.get(int(time / 2e5), value), value)
        name = "Gentle" if colour == "flow1" else "Reno"
        a.line([(k / 5, value) for k, value in least.items()], colour, name=name)
    a.label(20, 58, "Gentle", "flow1")
    a.label(20, 30, "Reno", "flow2")


RANKS = ("flow1", "flow2", "flow3", "flow4")


def blocks(c, x, y, row, w=30, h=28, names=None):
    """A vector as a row of blocks. Each block is the set of ranks whose values it holds."""
    for i, held in enumerate(row):
        left = x + i * w
        for k, rank in enumerate(sorted(held)):
            part = h / len(held)
            c.rect(left, y + k * part, w - 2, part, RANKS[rank], outline=False)
        c.add(
            "rect", x=left, y=y, width=w - 2, height=h, fill="none" if held else "[empty.fill]",
            stroke="[ink]" if held else "[link]", stroke_width=1.5,
        )  # fmt: skip
        if names and held:
            c.text(left + w / 2 - 1, y + h / 2, str(names[i]))


def collectives(c):
    """What four ranks hold before and after four collectives."""
    ranks = range(4)
    own, everyone = [[{r}] * 4 for r in ranks], [set(ranks)] * 4
    place = [list(ranks)] * 4
    panels = (
        ("AllReduce", own, [everyone] * 4, None, None),
        # The sum of a block is complete at the rank before the one that sent it first.
        ("ReduceScatter", own, [[everyone[0] if i == (r + 1) % 4 else set() for i in ranks] for r in ranks],
         None, None),
        ("AllGather", [[{r} if i == r else set() for i in ranks] for r in ranks],
         [[{i} for i in ranks]] * 4, None, None),
        ("all-to-all", own, [[{i} for i in ranks]] * 4, place, [[r] * 4 for r in ranks]),
    )  # fmt: skip
    for k, (title, before, after, names, then) in enumerate(panels):
        x, y = (k % 2) * 364, (k // 2) * 194
        c.text(x + 26, y + 12, title, align="start")
        for r in ranks:
            c.text(x + 8, y + 50 + r * 36, str(r), "quiet")
            blocks(c, x + 26, y + 36 + r * 36, before[r], names=names and names[r])
            blocks(c, x + 212, y + 36 + r * 36, after[r], names=then and then[r])
        arrow(c, x + 156, y + 104, x + 200)


def arrow(c, x1, y, x2):
    c.add("path", d=f"M{x1} {y}H{x2 - 8}", stroke="[ink]", stroke_width=2)
    c.add("path", d=f"M{x2} {y}L{x2 - 12} {y - 5}V{y + 5}Z", fill="[ink]")


def star(messages, ranks=4):
    """Run a schedule over one switch, as in examples/collectives."""
    import networkx as nx
    import simpy

    from ns.collectives.runner import Collective
    from ns.topos.network import Network

    env, hosts = simpy.Environment(), list(range(ranks))
    graph = nx.star_graph(["switch", *hosts])
    graph.add_node("switch", type="switch")
    graph.add_nodes_from(hosts, type="host")
    names = example("collectives/send_recv")
    run = Collective(
        Network(env, graph, rate=8e9, delay=0.5e-6), messages, hosts, roce=names["endpoints"]
    )
    env.run(until=run.done)
    return run


def ring(c):
    """The blocks of each rank at the start and after each step of a ring AllReduce."""
    from ns.collectives import ring_all_reduce

    messages = ring_all_reduce(4, 16_000)
    step = {m.id: step_of(messages, m) for m in messages}
    held = [[{r} for _ in range(4)] for r in range(4)]
    for s in range(7):
        x = 22 + s * 97
        c.text(x + 40, 12, "start" if s == 0 else str(s), "quiet" if s else "ink")
        if s:
            new = [[set(b) for b in row] for row in held]
            for m in messages:
                if step[m.id] == s:
                    i = m.offset // 4000
                    new[m.dst][i] = held[m.src][i] | (held[m.dst][i] if m.reduce else set())
            held = new
        for r in range(4):
            if s == 0:
                c.text(6, 54 + r * 50, str(r), "quiet")
            blocks(c, x, 34 + r * 50, held[r], w=21, h=40)
    assert all(b == {0, 1, 2, 3} for row in held for b in row)


def step_of(messages, m):
    """The step of a message: one more than the last of those it waits for."""
    return 1 + max((step_of(messages, messages[p]) for p in m.after), default=0)


def schedules(c):
    """Every message of eight collectives, from its start to its arrival."""
    from ns import collectives as ns

    size = 48_000
    panels = (
        ("ring AllReduce", ns.ring_all_reduce(4, size)),
        ("halving and doubling", ns.halving_doubling_all_reduce(4, size)),
        ("double tree", ns.double_tree_all_reduce(4, size)),
        ("hierarchical", ns.hierarchical_all_reduce(4, size, 2)),
        ("ReduceScatter", ns.ring_reduce_scatter(4, size)),
        ("AllGather", ns.ring_all_gather(4, size)),
        ("all-to-all", ns.all_to_all(4, size)),
        ("broadcast", ns.ring_broadcast(4, size)),
    )
    for k, (title, messages) in enumerate(panels):
        x, y = 22 + (k % 2) * 354, 34 + (k // 2) * 178
        run = star(messages)
        last = k // 2 == 3
        a = c.axes(
            x, y, 320, 116, (0, 170), (3.3, -0.3), range(0, 151, 50) if last else (), (),
            "time (µs)" if last else "", grid=False,
        )  # fmt: skip
        c.text(x, y - 20, title, align="start")
        end = run.completion_time * 1e6
        c.text(x + 320, y - 20, f"{end:.0f} µs", "quiet", "end")
        for r in range(4):
            c.text(x - 14, a.y(r), str(r), "quiet")
            c.add("line", x1=x, x2=x + 320, y1=a.y(r), y2=a.y(r), stroke="[grid]", stroke_width=3)
        for m in messages:
            x1, x2 = a.x(run.started[m.id] * 1e6), a.x(run.received[m.id].value * 1e6)
            colour = "flow1" if m.reduce else "flow2"
            times = run.started[m.id] * 1e6, run.received[m.id].value * 1e6
            c.note(
                title, "message", "adds" if m.reduce else "keeps", times[0], m.src, times[1], m.dst
            )
            y1, y2 = a.y(m.src), a.y(m.dst)
            c.add("line", x1=x1, y1=y1, x2=x2, y2=y2, stroke=f"[{colour}]", stroke_width=2.5)
            c.add("circle", cx=x2, cy=y2, r=4, fill=f"[{colour}]")
    foot = 34 + 4 * 178 + 22
    for x, colour, name in (
        (22, "flow1", "the receiver adds it"),
        (290, "flow2", "the receiver keeps it"),
    ):
        c.add("line", x1=x, x2=x + 34, y1=foot, y2=foot, stroke=f"[{colour}]", stroke_width=3)
        c.text(x + 44, foot, name, colour, "start")


def clear_to_send(c):
    """Two buffers, four chunks: when each is asked for, and when it has arrived."""
    run = program("collectives/clear-to-send", "clear_to_send.py")["run"]
    a = c.axes(104, 6, 586, 214, (0, 106), (0, 1), range(0, 101, 20), (), "time (µs)", grid=False)
    sender, rows = 34, (122, 182)
    a.c.rect(a.x(0), sender - 16, a.x(50) - a.x(0), 32, "plain", True, False)
    c.text(a.x(25), sender, "waits for rank 1", "quiet")
    c.text(0, sender, "rank 0", align="start")
    for k, y in enumerate(rows):
        c.text(0, y, f"buffer {k + 1}", align="start")
    for y in (sender, *rows):
        c.add("line", x1=104, x2=690, y1=y + 18, y2=y + 18, stroke="[grid]", stroke_width=2)
    for i, task in enumerate(run.plan.tasks):
        start, end = run.started[i] * 1e6, run.received[i].value * 1e6
        y = rows[task.chunk % 2]
        kind = "clear-to-send" if task.kind == 1 else "chunk"
        c.note("", "box", kind, start, f"buffer {task.chunk % 2 + 1}", end, task.chunk + 1)
        if task.kind == 1:
            c.add(
                "line", x1=a.x(start), y1=y - 16, x2=a.x(end), y2=sender + 22, stroke="[ack]",
                stroke_width=2.5, stroke_dasharray="7 5",
            )  # fmt: skip
        else:
            c.rect(a.x(start), y - 16, a.x(end) - a.x(start), 32, "flow1")
            c.text(a.x((start + end) / 2), y, f"chunk {task.chunk + 1}")
    c.text(a.x(50) - 10, 88, "clear-to-send", "ack", "end")


def training(c):
    """Three steps of four ranks."""
    names = example("training_steps")
    a = c.axes(
        22, 44, 668, 196, (0, 730), (4, 0), range(0, 701, 100), (), "time (µs)", grid=False
    )  # fmt: skip
    for compute, (start, run) in zip(names["COMPUTE"], names["train"](), strict=True):
        begin, end = start * 1e6, run.completion_time * 1e6
        for r, us in enumerate(compute):
            y, enter, all_in = a.y(r + 0.5), begin + us, begin + max(compute)
            c.note("", "box", "computes", begin, r, enter)
            c.note("", "box", "waits", enter, r, all_in)
            c.note("", "box", "AllReduce", all_in, r, end)
            c.rect(a.x(begin), y - 18, a.x(enter) - a.x(begin), 36, "host")
            if all_in > enter:
                c.rect(a.x(enter), y - 18, a.x(all_in) - a.x(enter), 36, "empty")
            c.rect(a.x(all_in), y - 18, a.x(end) - a.x(all_in), 36, "flow1")
    for r in range(4):
        c.text(8, a.y(r + 0.5), str(r), "quiet")
    for x, role, name in ((22, "host", "computes"), (190, "empty", "waits for rank 2"),
                          (430, "flow1", "AllReduce")):  # fmt: skip
        c.rect(x, 4, 24, 20, role)
        c.text(x + 34, 14, name, align="start")


def record(c):
    """Four packets on three links, from the files of Days and of ns.py."""
    names = example("record_and_compare")
    with tempfile.TemporaryDirectory() as folder:
        names["simulate"](1, Path(folder))
        records = (("Days", names["DAYS"]), ("ns.py", Path(folder)))
        found = [
            (name, [row.split(",") for row in (where / "departures.csv").read_text().split()[1:]])
            for name, where in records
        ]
    a = c.axes(104, 4, 586, 250, (0, 8.4), (0, 1), range(9), (), "time (µs)", grid=False)
    for half, (name, rows) in enumerate(found):
        top = 4 + half * 126
        c.text(0, top + 52, name, align="start")
        for k, link in enumerate(("0", "3", "4")):
            y = top + 16 + k * 36
            c.text(92, y, link, "quiet", "end")
            c.add("line", x1=104, x2=690, y1=y, y2=y, stroke="[grid]", stroke_width=3)
            for packet, time, where, *_ in rows:
                if where == link:
                    end = int(time) / 1000
                    start = end - (2 if link == "3" else 1)
                    role = f"flow{int(packet) // 6 + 1}"
                    c.note(name, "box", f"packet {packet}", start, f"link {link}", end, packet)
                    c.rect(a.x(start), y - 14, a.x(end) - a.x(start), 28, role)
                    c.text(a.x((start + end) / 2), y, packet)


def against_ns3(c):
    """The times of the table on the page."""
    page = (PAGES / "speed/ns-3.mdx").read_text()
    rows = re.findall(
        r"^\| (\d+ hosts) \| (UDP|TCP)[^|]*\| ([\d.]+) s \| ([\d.]+) s", page, re.MULTILINE
    )
    assert len(rows) == 4
    a = c.axes(146, 34, 520, 280, (0, 6), (0, 1), range(7), (), "time of a run (s)", grid=False)
    for x, role, name in ((146, "plain", "ns-3"), (260, "nspy", "ns.py")):
        c.rect(x, 4, 24, 20, role)
        c.text(x + 34, 14, name, align="start")
    for k, (hosts, traffic, other, ours) in enumerate(rows):
        y = 48 + k * 68
        c.text(0, y + 22, f"{traffic}, {hosts}", align="start")
        for j, (role, value) in enumerate((("plain", other), ("nspy", ours))):
            c.note("", "bar", "ns.py" if j else "ns-3", float(value), f"{traffic}, {hosts}")
            c.rect(146, y + j * 23, a.x(float(value)) - 146, 21, role)


def event_cost(c):
    """Events of 1,000 packets over one link, as counted by the program of the page."""
    run = program("speed/faster", "count_events.py")
    a = c.axes(276, 4, 400, 250, (0, 4000), (0, 1), range(0, 4001, 1000), (), "events", grid=False)
    for k, (name, events) in enumerate(run["counts"].items()):
        y = 8 + k * 41
        c.text(0, y + 15, name, align="start")
        c.note("", "bar", "events", events, name)
        c.rect(276, y, a.x(1000) - 276, 30, "flow1")
        if events > 1000:
            c.rect(a.x(1000), y, a.x(events) - a.x(1000), 30, "marked")


def sweep(c):
    """The mean delay of 32 runs of an M/M/1 queue, and the theory."""
    names = example("parallel_sweep")
    mu = names["SERVICE_RATE"]
    a = c.axes(
        44, 50, 640, 260, (0, 0.9), (0, 6), [0, 0.2, 0.4, 0.6, 0.8], range(0, 7, 2),
        "load", "mean delay (s)",
    )  # fmt: skip
    a.line(
        [(x / 100, 1 / (mu * (1 - x / 100))) for x in range(87)],
        "quiet",
        dashed=True,
        name="theory",
    )
    for role, load in zip(RANKS, names["LOADS"], strict=True):
        a.dots([(load, names["simulate"](load, seed)) for seed in names["SEEDS"]], role, 7, "run")
    a.label(0.68, 4.5, "theory", "quiet", "end")


def quickstart(c):
    """The queue of the switch in the quickstart, for three sizes."""
    queue = 'net.switches["switch"].egress_ports[net.port_numbers["switch", "server"]]'
    run = program(
        "quickstart",
        "two_flows.py",
        [
            ("def run(buffer_size):", "curves = []\n\n\ndef run(buffer_size):"),
            (
                "    env.run()\n",
                (
                    f"    q = {queue}\n    curves.append("
                    "watch(env, lambda: q.packet_count, lambda: q.packets_dropped))\n"
                ),
            ),
        ],
    )
    sizes = (10, 100, 1000)
    for k, (size, (count, dropped)) in enumerate(zip(sizes, run["curves"], strict=True)):
        last = k == 2
        top = 34 + k * 140
        most = max(value for _, value in count)
        a = c.axes(
            56, top, 628, 88, (0, 200), (0, most), range(0, 201, 50) if last else (), (0, most),
            "time (ms)" if last else "", f"room for {size}",
        )  # fmt: skip
        early = [(time / 1e3, value) for time, value in count if time <= 2e5]
        a.line(
            [*thin(early, 0.2), (200, early[-1][1])],
            "queue",
            steps=True,
            width=2,
            fill="queue.pale",
        )
        drops = [
            time / 1e3
            for (_, before), (time, after) in itertools.pairwise(dropped)
            if after > before and time <= 2e5
        ]
        shown = []
        for time in drops:
            if not shown or time - shown[-1] > 4:
                shown.append(time)
        a.crosses([(time, most) for time in shown], 6)


# The function that draws, and the height.
PLOTS = {
    "quickstart-queue": (quickstart, 480),
    "sources": (sources, 300),
    "monitors": (monitors, 380),
    "shared-places": (shared_places, 530),
    "own-scheduler": (own_scheduler, 230),
    "schedulers": (schedulers, 330),
    "red": (red, 420),
    "group-shares": (group_shares, 340),
    "incast": (incast, 410),
    "topologies": (topologies, 680),
    "choices": (choices, 250),
    "ecmp": (ecmp_paths, 250),
    "rail": (rail_paths, 250),
    "spraying": (spraying, 290),
    "backbone": (backbone, 330),
    "routings": (routings, 380),
    "tcp-window": (tcp_windows, 430),
    "tcp-queues": (tcp_queues, 580),
    "sack": (sack, 380),
    "bbr": (bbr, 380),
    "dcqcn-rate": (dcqcn, 380),
    "hpcc-queue": (hpcc, 380),
    "swift": (swift, 440),
    "plb": (plb, 220),
    "falcon": (falcon, 310),
    "nscc": (nscc, 360),
    "own": (own_control, 380),
    "collectives": (collectives, 390),
    "ring": (ring, 240),
    "schedules": (schedules, 790),
    "clear-to-send": (clear_to_send, 290),
    "training": (training, 310),
    "record": (record, 320),
    "against-ns3": (against_ns3, 380),
    "event-cost": (event_cost, 310),
    "sweep": (sweep, 380),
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
