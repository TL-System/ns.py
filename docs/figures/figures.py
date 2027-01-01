"""The diagrams in the documentation of ns.py. See ../README.md."""

import shutil
from pathlib import Path

from style import (
    CURVE,
    MUTED,
    ROLE,
    WIDTH,
    arrow,
    bend,
    build,
    link,
    mark,
    packet,
    queue,
    rule,
    step,
    text,
    tile,
    xl,
)

HERE = Path(__file__).resolve().parent


def one_packet(E):
    h, top, box = 124, 0, 126
    a, s, b = 0, 226, WIDTH - box
    w = WIDTH - 2 * s
    middle = top + 76
    tile(E, a, top, box, h, "host")
    text(E, a + box / 2, top + 22, "host a")
    text(E, a + box / 2, middle, "network\ncard")
    tile(E, s, top, w, h, "switch")
    text(E, WIDTH / 2, top + 22, "switch")
    tile(E, s + 14, middle - 22, 82, 44, "empty", "demux")
    arrow(E, s + 99, middle, s + 131, middle)
    tile(E, s + 134, middle - 22, 80, 44, "empty", "port")
    tile(E, b, top, box, h, "host")
    text(E, b + box / 2, top + 22, "host b")
    text(E, b + box / 2, middle, "sink")
    for x1, x2 in ((a + box, s), (s + w, b)):
        link(E, x1 + 4, middle, x2 - 4, middle)
        mark(E, (x1 + x2) / 2 - 10, middle, "flow1", w=22, h=16)
        text(E, (x1 + x2) / 2, middle - 26, "wire")
        text(E, (x1 + x2) / 2, middle + 26, "5000 ns")
    y = top + h + 20
    for x, time in ((box / 2, "0 ns"), (WIDTH / 2, "6000 ns"), (b + box / 2, "12000 ns")):
        text(E, x, y, time, MUTED)


def components(E):
    h, row = 140, 50
    y0, y1 = row / 2, h - row / 2
    for i, y in enumerate((y0, y1)):
        tile(E, 0, y - row / 2, 104, row, f"flow{i + 1}", f"source {i}")
        tile(E, WIDTH - 104, y - row / 2, 104, row, f"flow{i + 1}", f"sink {i}")
        arrow(E, 108, y, 144, y)
        arrow(E, WIDTH - 144, y, WIDTH - 108, y)
    x, w = 148, 150
    tile(E, x, 0, w, h, "switch")
    text(E, x + w / 2, 24, "port")
    queue(E, x + w / 2, h / 2, ["flow1", "flow2", "flow1"], places=4)
    text(E, x + w / 2, h - 24, "8 Mbit/s")
    end = WIDTH - 148 - 104
    tile(E, end, 0, 104, h, "switch", "demux")
    link(E, x + w + 4, h / 2, end - 4, h / 2)
    text(E, (x + w + end) / 2, h / 2 - 26, "wire")
    text(E, (x + w + end) / 2, h / 2 + 26, "2 ms")


def limits(E):
    """One port, and which of its packets each limit counts."""
    tile(E, 150, 0, 380, 120, "switch")
    text(E, 340, 24, "port")
    arrow(E, 88, 74, 146, 74)
    packet(E, 54, 74, "flow1")
    w, h, x0 = 46, 44, 176
    for k in range(5):
        tile(E, x0 + k * w, 52, w, h, "empty", radius=0)
        if k > 0:
            packet(E, x0 + (k + 0.5) * w, 74, "flow1", 30, 22)
    tile(E, 430, 52, 76, h, "empty", radius=0)
    packet(E, 468, 74, "flow1", 56, 22)
    link(E, 534, 74, WIDTH, 74, w=8)
    for y, x1, x2, name in (
        (146, x0 + w, 406, "waiting_limit: 4 are waiting"),
        (206, x0 + w, 506, "qlimit: 5 have a place"),
    ):
        rule(E, x1, y, x2, y, CURVE["queue"], w=3)
        for x in (x1, x2):
            rule(E, x, y - 9, x, y + 9, CURVE["queue"], w=3)
        text(E, (x0 + w + 506) / 2, y + 24, name)
    text(E, 590, 44, "being sent", MUTED)


def network(E):
    """The graph above, and the objects that Network makes of it below."""
    y = 30
    for x, name, role in ((120, "a", "host"), (340, "s", "switch"), (560, "b", "host")):
        e = mark(E, x, y, role, 52, 52, round_=True)
        e["strokeWidth"] = 2
        text(E, x, y, name)
    rule(E, 148, y, 312, y, w=3)
    rule(E, 368, y, 532, y, w=3)
    text(E, 230, y - 18, "8 Gbit/s", MUTED)
    text(E, 450, y - 18, "1 Gbit/s", MUTED)
    arrow(E, 340, 64, 340, 96)
    text(E, 356, 80, "Network(env, graph, ...)", align="left")
    top, h = 104, 84
    middle = top + h / 2
    tile(E, 0, top, 118, h, "host", "Host")
    tile(E, 252, top, 176, h, "switch")
    tile(E, 342, middle - 22, 74, 44, "empty", "Port")
    text(E, 297, middle, "demux")
    tile(E, WIDTH - 118, top, 118, h, "host", "Host")
    link(E, 122, middle, 248, middle, w=9)
    link(E, 432, middle, WIDTH - 122, middle, w=4)
    text(E, 185, middle - 24, "Wire")
    text(E, 495, middle - 24, "Wire")
    low = top + h + 26
    for x, name, align in (
        (0, 'hosts["a"]', "left"),
        (340, 'switches["s"]', "center"),
        (WIDTH, 'hosts["b"]', "right"),
    ):
        text(E, x, low, name, MUTED, align)
    text(E, 185, low + 30, 'wires["a", "s"]', MUTED)
    text(E, 440, low + 30, 'ports["s", "b"]', MUTED)


def link_time(E):
    """Three packets on one link: sent one after the other, on the wire together."""
    left, scale = 120, 62
    rows = ((34, "switch", "port"), (164, "plain", "sink"))
    for y, role, name in rows:
        tile(E, 0, y - 22, 96, 44, role, name)
        rule(E, left, y, WIDTH, y, CURVE["link"])

    def at(us):
        return left + 20 + us * scale

    for k, role in enumerate(("flow1", "flow2", "flow1")):
        corners = [(k, 34), (k + 1, 34), (k + 6, 164), (k + 5, 164)]
        band = xl.line(E, 0, 0, [[at(t), y] for t, y in [*corners, corners[0]]], ROLE[role][0])
        band.update(strokeWidth=1, backgroundColor=ROLE[role][2])
    text(E, at(3) + 12, 12, "each is sent for 1 µs", align="left")
    text(E, at(5.9), 84, "and travels for 5 µs", align="left")
    for us, name in ((0, "0"), (1, "1"), (2, "2"), (3, "3"), (6, "6"), (7, "7"), (8, "8 µs")):
        rule(E, at(us), 194, at(us), 202, MUTED)
        text(E, at(us), 218, name, MUTED)
    rule(E, left, 194, WIDTH, 194, MUTED)


def shared_buffer(E):
    """The same packets in two chains: on the left the places are never taken."""
    w, h = 326, 232
    for k, (title, shared) in enumerate((("two stages", False), ("one buffer", True))):
        x = k * (WIDTH - w)
        text(E, x + w / 2, 12, title)
        tile(E, x, 36, 150, h - 70, "switch")
        text(E, x + 75, 58, "port")
        queue(E, x + 75, 112, ["flow1", "flow2", "flow1", "flow2"] if shared else [], places=4)
        text(E, x + 75, 168, "4 of 4 taken" if shared else "0 of 4 taken")
        tile(E, x + 186, 36, 140, h - 70, "switch")
        text(E, x + 256, 58, "scheduler")
        arrow(E, x + 153, 112, x + 183, 112)
        if shared:
            packet(E, x + 256, 112, "flow2")
            text(E, x + 256, 168, "sends")
            bend(E, [(x + 256, 201), (x + 256, 226), (x + 75, 226), (x + 75, 201)], CURVE["queue"])
            text(E, x + 166, 246, "frees the place when sent")
        else:
            for i in range(10):
                packet(E, x + 208 + (i % 4) * 32, 88 + (i // 4) * 26, f"flow{i % 2 + 1}")
            text(E, x + 256, 168, "holds them all")
            text(E, x + 166, 246, "the limit never acts")


def emulation(E):
    left, zone, inner = 136, 252, 276
    w = WIDTH - zone - 2 * (inner - zone)
    centre, h, small, gap = inner + w / 2, 56, 44, 46
    ys = [44]
    for size in (h, small, small):
        ys.append(ys[-1] + size + gap)
    tile(E, zone, 0, WIDTH - zone, ys[3] + h + 24, "nspy")
    text(E, centre, 22, "ns.py, simulated time")
    text(E, left / 2, 22, "real time")
    names = ("ProxyPacketGenerator", "switch", "switch", "ProxySink")
    for i, (y, name) in enumerate(zip(ys, names, strict=True)):
        end = i in (0, 3)
        size, narrow = (h, 0) if end else (small, 60)
        tile(E, inner + narrow, y, w - 2 * narrow, size, "nspy" if end else "switch", name)
        if end:
            tile(E, 0, y, left, h, "host", "server" if i else "client")
            arrow(E, left + 4, y + h / 2, inner - 4, y + h / 2, both=True)
            text(E, (left + zone) / 2, y + h / 2 - 18, "real socket")
        if i < 3:
            y1, y2 = y + size + 4, ys[i + 1] - 4
            link(E, centre - 40, y1, centre - 40, y2)
            link(E, centre + 40, y2, centre + 40, y1)
            if i == 0:
                text(E, centre - 58, (y1 + y2) / 2, "requests", align="right")
                text(E, centre + 58, (y1 + y2) / 2, "replies", align="left")


def quickstart(E):
    h, box = 104, 112
    tile(E, 0, 0, box, h, "host", "client")
    tile(E, WIDTH - box, 0, box, h, "host", "server")
    x, w = 240, 200
    tile(E, x, 0, w, h, "switch")
    text(E, x + w / 2, 24, "switch")
    queue(E, x + w / 2, 66, ["flow1"] * 5, places=7)
    link(E, box + 4, h / 2, x - 4, h / 2, w=12)
    link(E, x + w + 4, h / 2, WIDTH - box - 4, h / 2, w=3)
    text(E, (box + x) / 2, h / 2 - 28, "1 Gbit/s")
    text(E, WIDTH - (box + x) / 2, h / 2 - 28, "100 Mbit/s")


def packet_time(E):
    """Three places, one packet: a slanted band for each link."""
    left, scale = 120, 42
    rows = {"host a": (34, "host"), "switch": (134, "switch"), "host b": (234, "host")}
    for name, (y, role) in rows.items():
        tile(E, 0, y - 22, 96, 44, role, name)
        rule(E, left, y, WIDTH, y, CURVE["link"])

    def at(us):
        return left + 20 + us * scale

    for start, y1, y2 in ((0, 34, 134), (6, 134, 234)):
        corners = [(start, y1), (start + 1, y1), (start + 6, y2), (start + 5, y2)]
        band = xl.line(E, 0, 0, [[at(t), y] for t, y in [*corners, corners[0]]], ROLE["flow1"][0])
        band.update(strokeWidth=1, backgroundColor=ROLE["flow1"][2])
    text(E, at(1), 12, "sending: 1 µs", align="left")
    text(E, at(4), 70, "on the wire: 5 µs", align="left")
    text(E, at(7), 112, "sending again: 1 µs", align="left")
    for us, name in ((0, "0"), (1, "1"), (6, "6"), (7, "7"), (12, "12 µs")):
        rule(E, at(us), 262, at(us), 270, MUTED)
        text(E, at(us), 286, name, MUTED)
    rule(E, left, 262, WIDTH, 262, MUTED)


def phases(E):
    """One nanosecond: what runs first in it."""
    w, h, gap = 158, 150, 16
    columns = (
        ("1", "arrivals", "ack", "an ACK\narrives"),
        ("2", "timers", "host", "the timeout\nis called off"),
        ("3", "service", "switch", "the port\nchooses"),
        ("4", "samples", "nspy", "a monitor\nlooks"),
    )
    for k, (number, name, role, what) in enumerate(columns):
        x = k * (w + gap)
        tile(E, x, 0, w, h, role)
        step(E, x + 26, 28, number)
        text(E, x + 48, 28, name, align="left")
        text(E, x + w / 2, 96, what)
        if k:
            arrow(E, x - gap + 1, h / 2, x - 1, h / 2)
    rule(E, 0, h + 20, WIDTH, h + 20, MUTED)
    for x in (0, WIDTH):
        rule(E, x, h + 12, x, h + 28, MUTED)
    text(E, WIDTH / 2, h + 42, "all at 6000 ns on the clock", MUTED)


def events(E):
    """The events of one packet over one link, in three ways of writing it."""
    left, scale = 284, 62
    rows = (
        ("processes", "plain", (0, 0, 1, 1, 1, 6)),
        ("port and wire", "nspy", (1, 6)),
        ("booked ahead", "nspy", (6,)),
    )
    for k, (name, role, times) in enumerate(rows):
        y = 26 + k * 66
        tile(E, 0, y - 24, 150, 48, role, name)
        text(E, 166, y, f"{len(times)} event{'s' if len(times) > 1 else ''}", align="left")
        rule(E, left - 14, y, WIDTH, y, CURVE["link"])
        for i, us in enumerate(times):
            before = times[:i].count(us)
            mark(E, left + us * scale + before * 19, y, "nspy", 16, 16, round_=True)
    foot = 206
    rule(E, left - 14, foot, WIDTH, foot, MUTED)
    for us, name in ((0, "0"), (1, "1 µs"), (6, "6 µs")):
        rule(E, left + us * scale, foot, left + us * scale, foot + 8, MUTED)
        text(E, left + us * scale, foot + 24, name, MUTED)


def packages(E):
    """Which package is responsible for which part of a network."""
    tile(E, 0, 0, WIDTH, 48, "nspy", "topos builds the network")
    tile(E, 0, 60, WIDTH, 48, "nspy", "collectives send over it")
    top, h = 126, 180
    for x, w, role, name in (
        (0, 180, "host", "host"),
        (206, 268, "switch", "switch"),
        (500, 180, "host", "host"),
    ):
        tile(E, x, top, w, h, role)
        text(E, x + w / 2, top + 22, name)
    for x, w, names in (
        (14, 152, ("flow", "packet", "shaper")),
        (220, 110, ("demux",)),
        (350, 110, ("port", "scheduler")),
        (514, 152, ("packet",)),
    ):
        for i, name in enumerate(names):
            y = top + 44 + i * 44 + (22 if len(names) == 2 else 44 if len(names) == 1 else 0)
            tile(E, x, y, w, 38, "empty", name, radius=6)
    y = top + 44 + 63
    arrow(E, 332, y, 348, y)
    link(E, 183, y, 203, y, w=5)
    link(E, 477, y, 497, y, w=5)


def ecn(E):
    """The three steps from a long queue to a slower sender."""
    box, h, y = 116, 84, 84
    tile(E, 0, y - h / 2, box, h, "host", "sender")
    tile(E, WIDTH - box, y - h / 2, box, h, "host", "receiver")
    x, w = 214, 218
    tile(E, x, 0, w, 126, "switch")
    step(E, x + 24, 24, 1)
    text(E, x + 46, 24, "port marks", align="left")
    queue(E, x + w / 2, y, ["flow1"] * 7, places=8, marked=(4, 5, 6))
    link(E, box + 4, y, x - 4, y, w=10)
    link(E, x + w + 4, y, WIDTH - box - 4, y, w=5)
    for k, px in enumerate((462, 494, 526)):
        packet(E, px, y - 24, "flow1", marked=k == 1)
    down = 184
    end = WIDTH - box / 2
    bend(
        E,
        [(end, y + h / 2 + 4), (end, down), (box / 2, down), (box / 2, y + h / 2 + 4)],
        CURVE["ack"],
    )
    step(E, WIDTH / 2 - 138, down + 28, 2)
    text(E, WIDTH / 2 - 114, down + 28, "ACKs report the marks", CURVE["ack"], "left")
    step(E, 14, y - h / 2 - 24, 3)
    text(E, 36, y - h / 2 - 24, "slows down", align="left")


FIGURES = {
    "one-packet": one_packet,
    "components": components,
    "shared-buffer": shared_buffer,
    "limits": limits,
    "network": network,
    "link-time": link_time,
    "emulation": emulation,
    "quickstart": quickstart,
    "packet-time": packet_time,
    "phases": phases,
    "events": events,
    "packages": packages,
    "ecn": ecn,
}
SVG = HERE.parent / "public/nspy-figures"

if __name__ == "__main__":
    build(FIGURES, {name: SVG / f"{name}.svg" for name in FIGURES}, HERE)
    # The README shows this one, also in the packages that are already published.
    for theme in ("", "-dark"):
        old = HERE.parent / f"emulation/emulation_mode{theme}.svg"
        shutil.copyfile(SVG / f"emulation{theme}.svg", old)
