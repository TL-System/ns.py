"""The look of all diagrams in the documentation of Days and of ns.py.

This file is the same in both repositories, as is colours.py. A figure is a function that returns
Excalidraw elements in the light colours. `build` writes them to NAME.excalidraw,
and draws that file twice: NAME.svg, and NAME-dark.svg with the dark colours.

It needs the Excalidraw skill, https://github.com/baochunli/excalidraw, whose
folder is in the environment variable EXCALIDRAW_SKILL.

Units are pixels of a figure that is 700 wide with its margin. On a phone it is
about 340 wide, so no text is smaller than 20.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SKILL = os.environ.get("EXCALIDRAW_SKILL", "")
if not SKILL:
    sys.exit("Set EXCALIDRAW_SKILL to a checkout of github.com/baochunli/excalidraw.")
sys.path.insert(0, str(Path(SKILL) / "scripts"))
import excalidraw_lib as xl  # ty: ignore[import-not-found]
from colours import CURVES, palette

xl.FONT_FAMILY = 2  # Helvetica
xl.ROUGHNESS = 0
xl.HEAD_ANGLE = 28

WIDTH = 680  # of the content; the SVG adds a margin of 10 on each side
SIZE = 20  # of all text
LINE = 2  # width of outlines and arrows
RADIUS = 10  # of the corners

(ROLE, T), (DARK_ROLE, DARK_T) = palette(0), palette(1)
TO_DARK = dict(zip(T.values(), DARK_T.values(), strict=True))
for _role in ROLE:
    TO_DARK.update(zip(ROLE[_role], DARK_ROLE[_role], strict=True))
TO_DARK.update(CURVES.values())
INK, MUTED = T["ink"], T["quiet"]
CURVE = {name: light for name, (light, _) in CURVES.items()}


def width(s):
    """The width of the longest line."""
    return xl.text_width(s, SIZE)


def text(E, x, y, s, colour=INK, align="center"):
    """Text with its middle at the height y, and its centre, left or right end at x."""
    w, h = width(s), len(s.split("\n")) * SIZE * 1.15
    left = {"left": x, "center": x - w / 2, "right": x - w}[align]
    t = xl.text(E, left, y - h / 2, s, SIZE, colour, align)
    t.update(width=w, height=h)
    return t


def tile(E, x, y, w, h, role, label=None, radius=RADIUS):
    """A box."""
    line, pale, _ = ROLE[role]
    r = xl.box(
        E,
        x,
        y,
        w,
        h,
        label,
        SIZE,
        pale,
        "solid",
        line,
    )
    r["strokeWidth"] = LINE
    r["roundness"] = {"type": 3, "value": radius} if radius else None
    if label:
        E[-1]["strokeColor"] = INK
        if width(label) > w - 16:
            sys.exit(f"{label!r} is too wide for its box")
    return r


def known(E, cx, cy, kind):
    """A label with what is known about a part. A dashed line means a test."""
    label = {"proved": "proved", "part": "proved in parts", "tested": "tested"}[kind]
    w = width(label) + 20
    line, fill, ink = {
        "proved": (CURVE["proved"], CURVE["proved"], T["bg"]),
        "part": (CURVE["proved"], "transparent", CURVE["proved"]),
        "tested": (MUTED, "transparent", MUTED),
    }[kind]
    style = "dashed" if kind == "tested" else "solid"
    r = xl.box(E, cx - w / 2, cy - 14, w, 28, label, SIZE, fill, style, line)
    r.update(strokeWidth=LINE, roundness={"type": 3, "value": 6})
    E[-1]["strokeColor"] = ink


def mark(E, cx, cy, role, w=11, h=11, round_=False):
    """A small filled shape: an event, or a packet."""
    line, _, solid = ROLE[role]
    f = xl.ellipse if round_ else xl.box
    e = f(E, cx - w / 2, cy - h / 2, w, h, None, SIZE, solid, stroke=line)
    e.update(strokeWidth=1, roundness=None)
    return e


def packet(E, cx, cy, role, w=26, h=18, marked=False, again=False, header=False):
    """A packet, seen from the side: its head is on the right.

    A marked packet has an orange band at its head, one that is sent again a second
    outline, and one that a switch has trimmed is only a header.
    """
    if header:
        w = 9
    if again:
        outer = mark(E, cx, cy, "empty", w + 8, h + 8)
        outer.update(strokeColor=ROLE[role][0], strokeWidth=LINE)
    body = mark(E, cx, cy, role, w, h)
    if marked:
        mark(E, cx + w / 2 - 4, cy, "marked", 8, h)
    return body


def lost(E, cx, cy, w=26, h=18):
    """A dropped packet: an empty dashed box with a cross."""
    e = xl.box(
        E, cx - w / 2, cy - h / 2, w, h, None, SIZE, "transparent", "dashed", CURVE["dropped"]
    )
    e.update(strokeWidth=LINE, roundness=None)
    for k in (1, -1):
        rule(E, cx - 7, cy - 7 * k, cx + 7, cy + 7 * k, CURVE["dropped"], w=3)


def token(E, cx, cy, size=15):
    """A token of a shaper, or a credit of a link: round, unlike a packet."""
    return mark(E, cx, cy, "flow3", size, size, round_=True)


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
    shape = xl.line(E, 0, 0, points, CURVE["link"])
    shape.update(strokeWidth=1, backgroundColor=CURVE["link"])


def queue(E, cx, cy, packets, places=None, marked=(), w=24, h=34):
    """The places of a buffer, with a packet in the first ones.

    The packet that leaves first is on the right and has number 0. `marked` has the
    numbers of the marked ones.
    """
    places = places or len(packets)
    x = cx - places * w / 2
    for i in range(places):
        tile(E, x + i * w, cy - h / 2, w, h, "empty", radius=0)
        k = places - 1 - i
        if k < len(packets):
            packet(E, x + (i + 0.5) * w, cy, packets[k], w - 8, h - 12, marked=k in marked)


def step(E, cx, cy, number):
    """The number of a step, in a circle."""
    e = xl.ellipse(E, cx - 14, cy - 14, 28, 28, str(number), SIZE, T["ink"], "solid", T["ink"])
    e["strokeWidth"] = 1
    E[-1]["strokeColor"] = T["bg"]


def arrow(E, x1, y1, x2, y2, colour=INK, dashed=False, both=False):
    a = xl.arrow(
        E,
        x1,
        y1,
        [[0, 0], [x2 - x1, y2 - y1]],
        head="triangle",
        stroke=colour,
        stroke_style="dashed" if dashed else "solid",
    )
    a["strokeWidth"] = LINE
    if both:
        a["startArrowhead"] = "triangle"
    return a


def bend(E, points, colour=INK, dashed=False):
    """An arrow with corners through absolute points."""
    x, y = points[0]
    a = xl.arrow(
        E,
        x,
        y,
        [[px - x, py - y] for px, py in points],
        head="triangle",
        stroke=colour,
        stroke_style="dashed" if dashed else "solid",
    )
    a["strokeWidth"] = LINE
    return a


def rule(E, x1, y1, x2, y2, colour=INK, dashed=False, w=LINE):
    ln = xl.line(E, x1, y1, [[0, 0], [x2 - x1, y2 - y1]], colour, "dashed" if dashed else "solid")
    ln["strokeWidth"] = w
    return ln


def draw(source, target, colours):
    """Draw an .excalidraw file as an SVG with a transparent background."""
    s = source.read_text()
    s = re.sub(r"#[0-9a-f]{6}", lambda m: colours.get(m[0], m[0]), s)
    drawing = json.loads(s)
    drawing["appState"]["viewBackgroundColor"] = "transparent"
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "figure.excalidraw"
        path.write_text(json.dumps(drawing))
        subprocess.run(
            [str(Path(SKILL) / "scripts/render.sh"), str(path)],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        svg = path.with_suffix(".svg").read_text()
    # Fonts with the same widths, for systems without Helvetica.
    svg = svg.replace("Helvetica, Segoe UI Emoji", "Helvetica, Arial, Liberation Sans, sans-serif")
    svg = re.sub(r"\d+\.\d{3,}", lambda m: f"{float(m[0]):.2f}".rstrip("0").rstrip("."), svg)
    seen = float(svg.split('viewBox="0 0 ')[1].split()[0])
    if seen > WIDTH + 21:
        sys.exit(f"{target.name} is {seen} wide, more than {WIDTH + 20}")
    target.write_text(svg + "\n")


def build(figures, targets, folder):
    """Write the figures. `targets` has the path of the light SVG for each name.

    With --svg, draw the .excalidraw files as they are, for example after a
    change on excalidraw.com. Further arguments are the names to build.
    """
    args = sys.argv[1:]
    only = [a for a in args if a != "--svg"] or list(figures)
    for name in only:
        source = folder / f"{name}.excalidraw"
        if "--svg" not in args:
            xl._seq = 0
            xl._used.clear()
            E = []
            figures[name](E)
            xl.save(str(source), E, source="https://github.com/baochunli/excalidraw")
        light = Path(targets[name])
        light.parent.mkdir(parents=True, exist_ok=True)
        draw(source, light, {})
        draw(source, light.with_stem(light.stem + "-dark"), TO_DARK)
        print(name)
