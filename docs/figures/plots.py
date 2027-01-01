"""The runs behind the data plots in the documentation of ns.py.

    uv run python docs/figures/plots.py [name ...]
    Rscript docs/figures/plots.R [name ...]

The first takes a program from the page that shows it, or from `examples/`, runs it, and
writes what a plot shows to data/NAME.csv. So the numbers of a figure are those of its
page. The second draws the plot. See ../README.md.

A row is one mark: a point of a line, a dot, a cross for a lost packet, a box from `x` to
`xend`. `steps` is a line that keeps its value until the next point.
"""

import contextlib
import csv
import io
import itertools
import math
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PAGES = ROOT / "docs/content/docs"


class Table:
    """The rows of one CSV file."""

    def __init__(self):
        self.rows = []

    def add(self, mark, series, x, y, xend="", label="", panel=""):
        numbers = [round(v, 5) if isinstance(v, float) else v for v in (x, xend, y)]
        self.rows.append((panel, mark, series, *numbers, label))

    def line(self, series, points, panel=""):
        for x, y in points:
            self.add("line", series, x, y, panel=panel)

    def steps(self, series, points, panel=""):
        """Keep a point only where the value changes, and the last one."""
        points = list(points)
        for i, (x, y) in enumerate(points):
            if i in (0, len(points) - 1) or y != points[i - 1][1]:
                self.add("steps", series, x, y, panel=panel)

    def dots(self, series, points, panel=""):
        for x, y in points:
            self.add("dot", series, x, y, panel=panel)

    def save(self, name):
        with (HERE / f"data/{name}.csv").open("w", newline="") as file:
            rows = csv.writer(file, lineterminator="\n")
            rows.writerow(("panel", "mark", "series", "x", "xend", "y", "label"))
            rows.writerows(self.rows)


def watch(env, *values, until=math.inf):
    """Run to the end, or to a time in seconds. Return, for each function in `values`, its
    value after every event as pairs (microseconds, value)."""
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


def thin(points, step, pick=lambda old, new: new):
    """One point for each step of x: the last one in it, or what `pick` keeps of two."""
    kept = {}
    for x, y in points:
        k = int(x / step)
        kept[k] = (x, pick(kept[k][1], y)) if k in kept else (x, y)
    return [points[0], *kept.values()]


def scaled(points, x=1.0, y=1.0):
    return [(px / x, py / y) for px, py in points]


# Start and chapter 2


def quickstart(t):
    """The queue of the switch in the quickstart, for three sizes."""
    queue = 'net.switches["switch"].egress_ports[net.port_numbers["switch", "server"]]'
    look = (
        f"    q = {queue}\n"
        "    curves.append(watch(env, lambda: q.packet_count, lambda: q.packets_dropped))\n"
    )
    run = program(
        "quickstart",
        "two_flows.py",
        [
            ("def run(buffer_size):", "curves = []\n\n\ndef run(buffer_size):"),
            ("    env.run()\n", look),
        ],
    )
    for size, (count, dropped) in zip((10, 100, 1000), run["curves"], strict=True):
        panel = f"room for {size}"
        early = [point for point in scaled(count, 1e3) if point[0] <= 200]
        # The highest and the last value of each step: a peak stays, and so does an empty queue.
        both = sorted(
            {*thin(early, 0.2, max), *thin(early, 0.2)}, key=lambda point: (point[0], -point[1])
        )
        t.steps("queue", [*both, (200, early[-1][1])], panel)
        last = -math.inf
        for (_, before), (time, after) in itertools.pairwise(scaled(dropped, 1e3)):
            if after > before and last + 4 < time <= 200:  # one cross for losses close together
                t.add("cross", "dropped", time, size, panel=panel)
                last = time


def sources(t):
    """Every packet of the four sources, at the time when it is sent."""
    run = program("building/sources", "four_sources.py")
    for name, sink in run["sinks"].items():
        for time, size in zip(sink.arrivals[0], sink.packet_sizes[0], strict=True):
            t.add("bar", name, time * 1e3, size)


def monitors(t):
    """The packets at the output, and the samples of both monitors."""
    look = "curve = watch(env, lambda: switch.egress_ports[0].packet_count, until=4.75)[0]"
    run = program("building/monitors", "monitors.py", [("env.run(until=4.75)", look)])
    t.steps("queue", [(0, 4), *scaled(run["curve"], 1e6)[1:]])
    for name, sizes in (
        ("PortMonitor", run["resident"].sizes),
        ("ServerMonitor", run["waiting"].sizes[0]),
    ):
        t.dots(name, [(0.5 * (k + 1), size) for k, size in enumerate(sizes)])


def shared_places(t):
    """The packets in both stages, without and with one buffer."""
    run = program(
        "building/shared-buffers",
        "shared.py",
        [
            ("    env.run()\n", "    return env, port, server\n"),
            ("run(shared=False)\nrun(shared=True)\n", ""),
        ],
    )
    for shared, panel in ((False, "two stages"), (True, "one buffer")):
        env, port, server = run["run"](shared)
        held, lost = watch(
            env,
            lambda s=server: s.total_packets() + (s.packet_in_service() is not None),
            lambda p=port: p.packets_dropped,
        )
        settled = dict(held)  # the last value of each instant
        t.steps("queue", scaled(settled.items(), 1e3), panel)
        drops = {}  # how many at each time: one cross above the other
        for (_, before), (time, after) in itertools.pairwise(lost):
            drops[time] = drops.get(time, 0) + after - before
        for time, count in drops.items():
            for k in range(count):
                t.add("cross", "dropped", time / 1e3, 5 + k, panel=panel)


def own_scheduler(t):
    """Four packets in the order of arrival, and the shortest first."""
    names = example("own_scheduler")
    sizes = (1500, 500, 1000, 100)
    for panel, name in (("in order of arrival", "FIFOServer"), ("shortest first", "ShortestFirst")):
        env = names["simpy"].Environment()
        server = names[name](env, 8e6)
        server.out = sink = names["PacketSink"](env)
        for number, size in enumerate(sizes):
            server.put(names["Packet"](0, size, number))
        env.run()
        for end, size in zip(sink.arrivals[0], sink.packet_sizes[0], strict=True):
            role = f"flow{sizes.index(size) + 1}"
            t.add("box", role, end * 1e3 - size / 1000, panel, end * 1e3, size)


# Chapter 3


def schedulers(t):
    """Eight packets on the link, in the order of each discipline."""
    run = program(
        "queues/schedulers",
        "disciplines.py",
        [
            ("def run(", "found = {}\n\n\ndef run("),
            ('print(f"{name:13}{order.classes}")', "found[name] = order.classes"),
        ],
    )
    for name, classes in run["found"].items():
        for i, number in enumerate(classes):
            t.add("box", f"flow{int(number) + 1}", i, name, i + 1, number)


def red(t):
    """The queue of a RED port, its average, and every drop."""
    run = program("queues/red", "red.py", [("env.run()", "")])
    port = run["port"]
    held, average, lost = watch(
        run["env"],
        lambda: port.packet_count,
        lambda: port.average_queue_size,
        lambda: port.packets_dropped,
    )
    t.steps("queue", scaled(held, 1e6))
    t.steps("average", scaled(average, 1e6))
    for (_, before), (time, after) in itertools.pairwise(lost):
        if after > before:
            t.add("cross", "dropped", time / 1e6, 17.6)


def ecn_run(t):
    """Bytes that wait at the port, and what became of each packet on arrival."""
    look = "curve = watch(env, lambda: queue.byte_size(0) / 1000)[0]"
    run = program("queues/ecn", "marking.py", [("env.run()", look)])
    t.steps("queue", run["curve"])
    for time, depth, fate in run["log"].arrivals:
        series = {"-": "no mark", "mark": "mark", "drop": "dropped"}[fate]
        t.add("cross" if fate == "drop" else "dot", series, time * 1e6, depth / 1000)


def ecn_ramp(t):
    """The share of 2000 seeds that marks a packet, and the formula."""
    names = example("ecn")
    runs = [names["marks"](names["ECNRamp"](2000, 6000, 0.5, 8000, seed=s)) for s in range(2000)]
    t.dots("measured", [(n + 1, sum(run[n] for run in runs) / len(runs)) for n in range(8)])
    t.line("below kmax", [(0, 0), (2, 0), (6, 0.5)])
    t.line("above kmax", [(6, 1), (8.4, 1)])


def group_shares(t):
    """The throughput of four flows, with one level of schedulers and with two."""
    names = example("two_level_shares")
    runs = {"one level": names["run"](1), "two levels": names["run"](2, credits=4)}
    for half, panel in enumerate(("all four send", "video a has stopped")):
        for name, rates in runs.items():
            for flow, rate in rates.items():
                t.add("bar", flow, rate[half], name, panel=panel)


def incast(t):
    """The queue in front of the receiver, for each of the four ways."""
    names = example("incast_side_by_side")
    for name, way in names["WAYS"].items():
        _, _, held = names["run"](way)
        early = {round(time * 1e3, 4): size / 1e3 for time, size in held if time <= 0.2e-3}
        t.steps(name, early.items())


# Chapter 4


def spraying(t):
    """Eight packets over four core switches, in each mode."""
    run = program(
        "routing/spraying",
        "spray.py",
        [
            ("feedback = {", "found = {}\nfeedback = {"),
            ("    print(policy, data, replies)", "    found[policy] = data"),
        ],
    )
    for mode, counts in run["found"].items():
        for core, count in enumerate(counts):
            t.add("count", "marked" if core == 1 else "flow1", count, mode, panel=f"core {core}")


def routings(t):
    """The longest of the four queues toward the spines, under three routings."""
    names = example(
        "adaptive_routing",
        [
            (
                "env.run(until=env.all_of([sender.action for sender in senders]))",
                (
                    "return env, [output for i, output in enumerate(net.switches[leaf].egress_ports) "
                    "if i in uplinks], senders"
                ),
            ),
        ],
    )
    for mode in ("ECMP", "random", "adaptive"):
        env, outputs, _ = names["run"](mode)
        held = watch(env, lambda o=outputs: max(x.byte_size for x in o), until=170e-6)[0]
        t.line(mode, thin(scaled(held, 1, 1e3), 0.5, max))


# Chapter 5


def tcp_windows(t):
    """The windows of Reno and CUBIC over three seconds."""
    names = example("tcp_side_by_side")
    for name in ("Reno", "CUBIC"):
        path = names["Path"](names["CONTROLS"][name]())
        cwnd = watch(path.env, lambda p=path: p.control.cwnd, until=3)[0]
        t.line(name, thin(scaled(cwnd, 1e6, 1000), 0.004))


def tcp_queues(t):
    """The queue under each of four congestion controls."""
    names = example("tcp_side_by_side")
    for name, control in names["CONTROLS"].items():
        path = names["Path"](control())
        held = watch(path.env, lambda p=path: p.queue.total_packets(), until=3)[0]
        t.line(name, thin(scaled(held, 1e6), 0.005, max))


def sack(t):
    """Every segment that both senders send, by its number, over time."""
    tap = (
        "there, b, back, a\n"
        "    log = sent[sender_class.__name__] = []\n"
        "    a.out = type('Tap', (), {'put': lambda self, packet, port=port, log=log, env=env: "
        "(log.append((env.now * 1e3, packet.packet_id // 1000)), port.put(packet))[1]})()\n"
    )
    run = program(
        "transport/sack",
        "sack.py",
        [
            ("for sender_class, sink_class in", "sent = {}\n\nfor sender_class, sink_class in"),
            ("there, b, back, a\n", tap),
        ],
    )
    for name, log in run["sent"].items():
        seen = set()
        for time, number in log:
            t.add("dot", "again" if number in seen else "first", time, number, panel=name)
            seen.add(number)


def bbr(t):
    """Packets in flight of a BBR flow, with its states."""
    run = program("transport/bbr", "bbr.py", [("env.run()\n", "")])
    rules = run["rules"]
    flight, state = watch(run["env"], lambda: rules.inflight, lambda: rules.state)
    for name, times in itertools.groupby(state, key=lambda pair: pair[1]):
        begin, *rest = [time / 1e3 for time, _ in times]
        if rest and rest[-1] - begin > 5:
            t.add("band", name, begin, "", rest[-1])
    t.line("in flight", thin(scaled(flight, 1e3, 1000), 1))


def dcqcn(t):
    """The rates of two DCQCN senders, until each is done."""
    names = example("dcqcn", [("    env.run()\n", "    return env, senders\n")])
    with contextlib.redirect_stdout(io.StringIO()):
        env, senders = names["main"]()
        rates = watch(
            env,
            *(lambda s=s: None if s.snd_una == s.size else s.rate for s in senders),
            until=5.6e-3,
        )
    for k, rate in enumerate(rates):
        points = [(time / 1e3, value / 1e9) for time, value in rate if value is not None]
        t.steps(f"flow {k}", thin(points, 0.005))


def hpcc(t):
    """The queue with and without HPCC."""
    names = example("hpcc", [("    # Printed: the queue", "    return lengths\n    # Printed:")])
    for use, name in ((False, "without"), (True, "HPCC")):
        t.line(name, enumerate(names["run"](use)))


def swift(t):
    """The smoothed delay of a Swift flow and its target, and its window."""
    look = "delay, window = watch(env, lambda: cc.smoothed_delay_ns or 0, lambda: cc.cwnd, until=400e-6)"
    run = program(
        "transport/swift",
        "swift_delay.py",
        [
            ("for us in (", "for us in () and ("),
            ("\nenv.run()\n", f"\n{look}\n"),
            ("assert sender", "assert 1 or sender"),
        ],
    )
    t.add("level", "target", "", run["cc"].target_delay / 1e3)
    t.steps("delay", thin(scaled(run["delay"], 1, 1e3), 0.5))
    t.steps("window", thin(run["window"], 0.5))


def falcon(t):
    """What each reply of Falcon says about the 20 packets."""
    note = (
        "found = []\n\n\ndef replies(packet):\n"
        "    found.append((env.now * 1e6, packet.ack // 1000, packet.bitmap))\n"
    )
    run = program("transport/falcon", "falcon.py", [("def replies(packet):\n", note)])
    for time, base, bitmap in run["found"]:
        for i in range(20):
            there = i < base or (bitmap >> (i - base)) & 1
            missing = not there and i < base + bitmap.bit_length()
            state = "arrived" if there else "missing" if missing else "open"
            t.add("cell", state, i, f"{time:.1f}")


def nscc(t):
    """The windows of two NSCC senders, of which the second starts later."""
    run = program("transport/nscc", "nscc.py", [("for us in (50,", "for us in () and (50,")])
    first, second = watch(run["env"], *(lambda cc=cc: cc.cwnd for cc in run["windows"]), until=4e-4)
    t.steps("a", thin(scaled(first, 1, 1e3), 0.5))
    t.steps("b", thin([(x, y / 1e3) for x, y in second if x >= 100], 0.5))


def own_control(t):
    """The windows of two congestion controls that share a link."""
    names = example("own_congestion_control")
    env, windows, _ = names["run"](names["Gentle"], names["TCPReno"])
    curves = watch(env, *(lambda cc=cc: cc.cwnd for cc in windows), until=30)
    for name, curve in zip(("Gentle", "Reno"), curves, strict=True):
        # Duplicate ACKs add to the window for a moment. The least value of each fifth of a
        # second leaves this out.
        t.line(name, thin(scaled(curve, 1e6, 1000), 0.2, min)[1:])


# Chapters 6 to 8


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


def schedules(t):
    """Every message of eight collectives, from its start to its arrival."""
    from ns import collectives as ns

    size = 48_000
    for name, messages in (
        ("ring AllReduce", ns.ring_all_reduce(4, size)),
        ("halving and doubling", ns.halving_doubling_all_reduce(4, size)),
        ("double tree", ns.double_tree_all_reduce(4, size)),
        ("hierarchical", ns.hierarchical_all_reduce(4, size, 2)),
        ("ReduceScatter", ns.ring_reduce_scatter(4, size)),
        ("AllGather", ns.ring_all_gather(4, size)),
        ("all-to-all", ns.all_to_all(4, size)),
        ("broadcast", ns.ring_broadcast(4, size)),
    ):
        run = star(messages)
        panel = f"{name}: {run.completion_time * 1e6:.0f} µs"
        for m in messages:
            start, end = run.started[m.id] * 1e6, run.received[m.id].value * 1e6
            t.add("message", "adds" if m.reduce else "keeps", start, m.src, end, m.dst, panel)


def clear_to_send(t):
    """Two buffers, four chunks: when each is asked for, and when it has arrived."""
    run = program("collectives/clear-to-send", "clear_to_send.py")["run"]
    for i, task in enumerate(run.plan.tasks):
        kind = "clear-to-send" if task.kind == 1 else "chunk"
        start, end = run.started[i] * 1e6, run.received[i].value * 1e6
        t.add("box", kind, start, f"buffer {task.chunk % 2 + 1}", end, task.chunk + 1)


def training(t):
    """Three steps of four ranks."""
    names = example("training_steps")
    for compute, (start, run) in zip(names["COMPUTE"], names["train"](), strict=True):
        begin, end = start * 1e6, run.completion_time * 1e6
        together = begin + max(compute)
        for rank, us in enumerate(compute):
            t.add("box", "computes", begin, rank, begin + us)
            if us < max(compute):
                t.add("box", "waits", begin + us, rank, together)
            t.add("box", "AllReduce", together, rank, end)


def record(t):
    """Four packets on three links, from the files of Days and of ns.py."""
    names = example("record_and_compare")
    with tempfile.TemporaryDirectory() as folder:
        names["simulate"](1, Path(folder))
        for panel, where in (("Days", names["DAYS"]), ("ns.py", Path(folder))):
            for row in (where / "departures.csv").read_text().split()[1:]:
                packet, time, link, *_ = row.split(",")
                end = int(time) / 1000
                start = end - (2 if link == "3" else 1)
                role = f"flow{int(packet) // 6 + 1}"
                t.add("box", role, start, f"link {link}", end, packet, panel)


def against_ns3(t):
    """The times of the table on the page."""
    page = (PAGES / "speed/ns-3.mdx").read_text()
    rows = re.findall(
        r"^\| (\d+ hosts) \| (UDP|TCP)[^|]*\| ([\d.]+) s \| ([\d.]+) s", page, re.MULTILINE
    )
    assert len(rows) == 4
    for hosts, traffic, other, ours in rows:
        for name, seconds in (("ns-3", other), ("ns.py", ours)):
            t.add("bar", name, float(seconds), f"{traffic}, {hosts}")


def event_cost(t):
    """Events of 1,000 packets over one link, as counted by the program of the page."""
    for name, events in program("speed/faster", "count_events.py")["counts"].items():
        t.add("bar", "events", events, name)


def sweep(t):
    """The mean delay of 32 runs of an M/M/1 queue, and the theory."""
    names = example("parallel_sweep")
    mu = names["SERVICE_RATE"]
    t.line("theory", [(x / 100, 1 / (mu * (1 - x / 100))) for x in range(87)])
    for load in names["LOADS"]:
        t.dots("run", [(load, names["simulate"](load, seed)) for seed in names["SEEDS"]])


PLOTS = {
    "quickstart-queue": quickstart,
    "sources": sources,
    "monitors": monitors,
    "shared-places": shared_places,
    "own-scheduler": own_scheduler,
    "schedulers": schedulers,
    "red": red,
    "ecn-run": ecn_run,
    "ecn-ramp": ecn_ramp,
    "group-shares": group_shares,
    "incast": incast,
    "spraying": spraying,
    "routings": routings,
    "tcp-window": tcp_windows,
    "tcp-queues": tcp_queues,
    "sack": sack,
    "bbr": bbr,
    "dcqcn-rate": dcqcn,
    "hpcc-queue": hpcc,
    "swift": swift,
    "falcon": falcon,
    "nscc": nscc,
    "own": own_control,
    "schedules": schedules,
    "clear-to-send": clear_to_send,
    "training": training,
    "record": record,
    "against-ns3": against_ns3,
    "event-cost": event_cost,
    "sweep": sweep,
}

if __name__ == "__main__":
    for name in sys.argv[1:] or PLOTS:
        table = Table()
        PLOTS[name](table)
        table.save(name)
        print(name)
