"""The diagrams in the documentation of ns.py. See ../README.md."""

import shutil
from pathlib import Path

from style import MUTED, ROLE, WIDTH, arrow, build, mark, text, tile, xl

HERE = Path(__file__).resolve().parent


def link(E, x1, y1, x2, y2, w=6):
    """A wire in the direction of its packets, thicker for a higher rate."""
    length, head, wide = abs(x2 - x1) + abs(y2 - y1), 20, max(w + 10, 12) / 2
    dx, dy = (x2 - x1) / length, (y2 - y1) / length
    outline = (
        (0, w / 2),
        (length - head, w / 2),
        (length - head, wide),
        (length, 0),
        (length - head, -wide),
        (length - head, -w / 2),
        (0, -w / 2),
        (0, w / 2),
    )
    points = [[x1 + u * dx - v * dy, y1 + u * dy + v * dx] for u, v in outline]
    colour = ROLE["wire"][0]
    shape = xl.line(E, 0, 0, points, colour)
    shape.update(strokeWidth=1, backgroundColor=colour)


def queue(E, cx, cy, packets, places=None):
    """The places of a buffer, with a packet in the first ones."""
    places = places or len(packets)
    w, h = 24, 34
    x = cx - places * w / 2
    for i in range(places):
        tile(E, x + i * w, cy - h / 2, w, h, "empty", radius=0)
        # The packet that leaves first is on the right.
        k = places - 1 - i
        if k < len(packets):
            mark(E, x + (i + 0.5) * w, cy, packets[k], w=14, h=22)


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
        mark(E, (x1 + x2) / 2 - 10, middle, "flow0", w=22, h=16)
        text(E, (x1 + x2) / 2, middle - 26, "wire")
        text(E, (x1 + x2) / 2, middle + 26, "5000 ns")
    y = top + h + 20
    for x, time in ((box / 2, "0 ns"), (WIDTH / 2, "6000 ns"), (b + box / 2, "12000 ns")):
        text(E, x, y, time, MUTED)


def components(E):
    h, row = 140, 50
    y0, y1 = row / 2, h - row / 2
    for i, y in enumerate((y0, y1)):
        tile(E, 0, y - row / 2, 104, row, f"flow{i}", f"source {i}")
        tile(E, WIDTH - 104, y - row / 2, 104, row, f"flow{i}", f"sink {i}")
        arrow(E, 108, y, 144, y)
        arrow(E, WIDTH - 144, y, WIDTH - 108, y)
    x, w = 148, 150
    tile(E, x, 0, w, h, "switch")
    text(E, x + w / 2, 24, "port")
    queue(E, x + w / 2, h / 2, ["flow0", "flow1", "flow0"], places=4)
    text(E, x + w / 2, h - 24, "8 Mbit/s")
    end = WIDTH - 148 - 104
    tile(E, end, 0, 104, h, "switch", "demux")
    link(E, x + w + 4, h / 2, end - 4, h / 2)
    text(E, (x + w + end) / 2, h / 2 - 26, "wire")
    text(E, (x + w + end) / 2, h / 2 + 26, "2 ms")


def shared_buffer(E):
    h = 150
    tile(E, 0, 0, 200, h, "switch")
    text(E, 100, 24, "port")
    queue(E, 100, h / 2, ["flow0", "flow1", "flow0", "flow1"])
    text(E, 100, h - 26, "holds the places")
    x, w = 324, 160
    tile(E, x, 0, w, h, "switch")
    text(E, x + w / 2, 24, "scheduler")
    mark(E, x + w / 2, h / 2, "flow1", w=14, h=22)
    text(E, x + w / 2, h - 26, "sends")
    tile(E, WIDTH - 90, 0, 90, h, "plain", "sink")
    arrow(E, 204, 52, x - 4, 52)
    text(E, (200 + x) / 2, 34, "packet")
    arrow(E, x - 4, 88, 204, 88)
    text(E, (200 + x) / 2, 118, "frees\nthe place")
    arrow(E, x + w + 4, h / 2, WIDTH - 94, h / 2)
    text(E, (x + w + WIDTH - 90) / 2, h / 2 - 18, "packet")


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
    queue(E, x + w / 2, 66, ["flow0"] * 5, places=7)
    link(E, box + 4, h / 2, x - 4, h / 2, w=12)
    link(E, x + w + 4, h / 2, WIDTH - box - 4, h / 2, w=3)
    text(E, (box + x) / 2, h / 2 - 28, "1 Gbit/s")
    text(E, WIDTH - (box + x) / 2, h / 2 - 28, "100 Mbit/s")


FIGURES = {
    "one-packet": one_packet,
    "components": components,
    "shared-buffer": shared_buffer,
    "emulation": emulation,
    "quickstart": quickstart,
}
SVG = HERE.parent / "public/nspy-figures"

if __name__ == "__main__":
    build(FIGURES, {name: SVG / f"{name}.svg" for name in FIGURES}, HERE)
    # The README shows this one, also in the packages that are already published.
    for theme in ("", "-dark"):
        old = HERE.parent / f"emulation/emulation_mode{theme}.svg"
        shutil.copyfile(SVG / f"emulation{theme}.svg", old)
