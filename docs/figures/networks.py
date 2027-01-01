"""The drawings of networks and of blocks of data, as SVG in two themes with plain Python.

    uv run python docs/figures/networks.py [name ...]

The places of nodes, the paths and the blocks come from ns.py itself. See ../README.md.
"""

import itertools
import math
import sys
from html import escape
from pathlib import Path
from typing import Any

from colours import CURVES, palette
from plots import example, program

FOLDER = Path(__file__).resolve().parent.parent / "public/nspy-figures"
FONT = "Helvetica, Arial, Liberation Sans, sans-serif"
SIZE = 20


class Canvas:
    """A figure. A colour in it is a name, such as "flow1" for a line, or "flow1.fill" and
    "flow1.pale" for a surface."""

    def __init__(self, height):
        self.height = height
        self.parts = []

    def add(self, tag, text=None, **options):
        names = {key.replace("_", "-"): value for key, value in options.items()}
        shown = " ".join(
            f'{key}="{round(value, 2) if isinstance(value, float) else value}"'
            for key, value in names.items()
            if value is not None
        )
        self.parts.append(f"<{tag} {shown}/>" if text is None else f"<{tag} {shown}>{text}</{tag}>")

    def text(self, x, y, s, colour="ink", align="middle", halo=False):
        """Text with its middle at the height y. `halo` hides a line behind it."""
        for i, line in enumerate(s.split("\n")):
            self.add(
                "text",
                escape(line),
                x=x,
                y=y + 7 + i * 23 - (s.count("\n") * 23) / 2,
                text_anchor=align,
                fill=f"[{colour}]",
                **({"stroke": "[bg]", "stroke_width": 6, "paint_order": "stroke"} if halo else {}),
            )

    def rect(self, x, y, w, h, role, pale=False, outline=True):
        self.add(
            "rect",
            x=x,
            y=y,
            width=w,
            height=h,
            fill=f"[{role}.{'pale' if pale else 'fill'}]",
            **({"stroke": f"[{role}.line]", "stroke_width": 1} if outline else {}),
        )

    def save(self, name):
        for theme, ending in enumerate(("", "-dark")):
            roles, tokens = palette(theme)
            colours = {"bg": tokens["bg"], "grid": roles["link"][2]}
            colours |= {key: pair[theme] for key, pair in CURVES.items()}
            for role, (line, pale, fill) in roles.items():
                colours |= {f"{role}.line": line, f"{role}.pale": pale, f"{role}.fill": fill}

            body = "\n".join(self.parts)
            for key, colour in colours.items():
                body = body.replace(f'"[{key}]"', f'"{colour}"')
            (FOLDER / f"{name}{ending}.svg").write_text(
                f'<svg xmlns="http://www.w3.org/2000/svg" width="700" height="{self.height}" '
                f'viewBox="0 0 700 {self.height}" font-family="{FONT}" font-size="{SIZE}">\n'
                f"{body}\n</svg>\n"
            )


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


# The function that draws, and the height.
DRAWINGS = {
    "topologies": (topologies, 680),
    "choices": (choices, 250),
    "ecmp": (ecmp_paths, 250),
    "rail": (rail_paths, 250),
    "backbone": (backbone, 330),
    "plb": (plb, 220),
    "collectives": (collectives, 390),
    "ring": (ring, 240),
}

if __name__ == "__main__":
    for name in sys.argv[1:] or DRAWINGS:
        draw, height = DRAWINGS[name]
        canvas = Canvas(height)
        draw(canvas)
        canvas.save(name)
        print(name)
