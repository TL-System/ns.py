"""The look of all diagrams in the documentation of Days and of ns.py.

This file is the same in both repositories. A figure is a function that returns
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

xl.FONT_FAMILY = 2  # Helvetica
xl.ROUGHNESS = 0
xl.HEAD_ANGLE = 28

WIDTH = 680  # of the content; the SVG adds a margin of 10 on each side
SIZE = 20  # of all text
LINE = 2  # width of outlines and arrows
RADIUS = 10  # of the corners

# The colours of days.sh, by the names in its globals.css: light, dark.
TOKENS = {
    "bg": ("#ffffff", "#0e1314"),
    "soft": ("#f1f4f3", "#171e20"),
    "ink": ("#12181a", "#eaf0ee"),
    "ink3": ("#5b676a", "#93a09e"),
    "s": ("#2766e3", "#1d8ae3"),
    "multi": ("#5b11ab", "#bc9cff"),
    "serial": ("#1d2c4a", "#d7eaff"),
    "metal": ("#d42280", "#d34eaf"),
    "py": ("#ad7b02", "#f8cf5e"),
    "p": ("#005a2d", "#07ac78"),
    "g": ("#04798c", "#2ad8dd"),
    "no": ("#a40000", "#f43d34"),
    "so": ("#7b8587", "#a3afa9"),
    "c1": ("#ffb4b0", "#a5334d"),
    "c3": ("#9fbb55", "#365800"),
    "c5": ("#8fe8ea", "#04707a"),
    "c6": ("#df7cb8", "#6f1868"),
    "c7": ("#b4d3ff", "#0c4a9c"),
}
# What each of them means in the figures.
ROLES = {
    "days": "s",  # programs of Days as a whole; on an engine, CUDA
    "cuda": "s",
    "metal": "metal",
    "multicore": "multi",
    "serial": "serial",
    "nspy": "py",  # inside a simulation of ns.py
    "guard": "g",  # LeanGuard, and ACCEPT
    "refused": "no",  # REJECT
    "host": "c1",  # hosts and real programs
    "switch": "c3",  # switches, their ports and schedulers
    "wire": "c5",
    "flow0": "c7",  # packets of flow 0
    "flow1": "c6",  # packets of flow 1
}


def palette(theme):
    """For each role: the line, the pale fill, and the fill of a small mark."""

    def mix(a, share, b):
        pairs = zip(bytes.fromhex(a[1:]), bytes.fromhex(b[1:]), strict=True)
        return "#" + "".join(f"{round(x * share + y * (1 - share)):02x}" for x, y in pairs)

    t = {name: colours[theme] for name, colours in TOKENS.items()}
    found = {
        "ink": (t["ink"],) * 3,
        "plain": (t["ink3"], t["soft"], t["so"]),
        "empty": (t["ink3"], t["bg"], t["bg"]),
    }
    for role, name in ROLES.items():
        c = t[name]
        if name.startswith("c"):  # a part of a figure: a pale fill and a darker line
            found[role] = (mix(c, 0.5, t["ink"]), mix(c, 0.62, t["bg"]), c)
        else:
            found[role] = (c, mix(c, (0.14, 0.2)[theme], t["bg"]), c)
    return found, t


(ROLE, T), (DARK_ROLE, DARK_T) = palette(0), palette(1)
TO_DARK = dict(zip(T.values(), DARK_T.values(), strict=True))
for _role in ROLE:
    TO_DARK.update(zip(ROLE[_role], DARK_ROLE[_role], strict=True))
INK, MUTED = T["ink"], T["ink3"]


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
        "proved": (T["p"], T["p"], T["bg"]),
        "part": (T["p"], "transparent", T["p"]),
        "tested": (T["so"], "transparent", T["ink3"]),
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
