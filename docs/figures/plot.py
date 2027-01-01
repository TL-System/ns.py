"""Plots for the documentation, written as SVG in two themes with plain Python.

A plot has the letters, the sizes and the colours of the drawings. It is 700 wide, as
they are, and about 340 wide on a phone, so no text is smaller than 20.
"""

import csv
from html import escape
from pathlib import Path

from colours import CURVES, palette

FOLDER = Path(__file__).resolve().parent.parent / "public/nspy-figures"
DATA = Path(__file__).resolve().parent / "data"
FONT = "Helvetica, Arial, Liberation Sans, sans-serif"
SIZE = 20


class Canvas:
    """A figure with one or more pairs of axes. A colour in it is a name, such as
    "flow1" for the line of a plot, or "flow1.fill" and "flow1.pale" for a surface."""

    def __init__(self, height):
        self.height = height
        self.parts = []
        self.data = []

    def note(self, panel, mark, series, x, y, xend="", label=""):
        """Keep one mark of a run for data/NAME.csv, in the units of the axes."""
        numbers = [round(v, 5) if isinstance(v, float) else v for v in (x, xend, y)]
        self.data.append((panel, mark, series, *numbers, label))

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

    def axes(self, *args, **options):
        return Axes(self, *args, **options)

    def save(self, name):
        if self.data:
            DATA.mkdir(exist_ok=True)
            with (DATA / f"{name}.csv").open("w", newline="") as file:
                rows = csv.writer(file, lineterminator="\n")
                rows.writerow(("panel", "mark", "series", "x", "xend", "y", "label"))
                rows.writerows(self.data)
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


class Axes:
    """One pair of axes. `x` and `y` are the ranges; ticks are numbers, or pairs of a
    number and its text. The name of the y axis stands above it, so that it can be read."""

    def __init__(
        self, canvas, left, top, width, height, x, y, xticks, yticks, xname="", yname="", grid=True
    ):
        self.c, self.left, self.top, self.w, self.h = canvas, left, top, width, height
        self.xr, self.yr, self.panel = x, y, yname
        for tick in yticks:
            value, label = tick if isinstance(tick, tuple) else (tick, f"{tick:g}")
            h = self.y(value)
            if grid:
                canvas.add("line", x1=left, x2=left + width, y1=h, y2=h, stroke="[grid]")
            canvas.text(left - 10, h, label, "quiet", "end")
        for tick in xticks:
            value, label = tick if isinstance(tick, tuple) else (tick, f"{tick:g}")
            v, foot = self.x(value), top + height
            canvas.add("line", x1=v, x2=v, y1=foot, y2=foot + 6, stroke="[quiet]", stroke_width=2)
            canvas.text(v, foot + 21, label, "quiet")
        canvas.add(
            "line",
            x1=left,
            x2=left + width,
            y1=top + height,
            y2=top + height,
            stroke="[quiet]",
            stroke_width=2,
        )
        if yname:
            canvas.text(0, top - 26, yname, "ink", "start")
        if xname:
            canvas.text(left + width, top + height + 48, xname, "ink", "end")

    def x(self, value):
        return self.left + (value - self.xr[0]) / (self.xr[1] - self.xr[0]) * self.w

    def y(self, value):
        return self.top + self.h - (value - self.yr[0]) / (self.yr[1] - self.yr[0]) * self.h

    def line(self, points, colour, steps=False, width=3, dashed=False, fill=None, name=""):
        """A curve through (x, y). With `steps` a value holds until the next one."""
        points = list(points)
        for i, (px, py) in enumerate(points):
            if not steps or i in (0, len(points) - 1) or py != points[i - 1][1]:
                self.c.note(self.panel, "steps" if steps else "line", name or colour, px, py)
        path, last = "", None
        for px, py in points:
            px, py = round(self.x(px), 1), round(self.y(py), 1)
            if last is None:
                path = f"M{px} {py}"
            elif steps and py != last:
                path += f"H{px}V{py}"
            elif not steps:
                path += f"L{px} {py}"
            last = py
        if steps and points:
            path += f"H{round(self.x(points[-1][0]), 1)}"
        if fill:
            foot, first = round(self.y(self.yr[0]), 1), round(self.x(points[0][0]), 1)
            self.c.add("path", d=f"{path}V{foot}H{first}Z", fill=f"[{fill}]")
        self.c.add(
            "path",
            d=path,
            fill="none",
            stroke=f"[{colour}]",
            stroke_width=width,
            stroke_linejoin="round",
            stroke_dasharray="8 6" if dashed else None,
        )

    def level(self, value, label="", colour="quiet", at="right"):
        """A dashed horizontal line with its name just above it."""
        h = self.y(value)
        self.c.note(self.panel, "level", colour, "", value, label=label)
        self.c.add(
            "line",
            x1=self.left,
            x2=self.left + self.w,
            y1=h,
            y2=h,
            stroke=f"[{colour}]",
            stroke_width=2,
            stroke_dasharray="8 6",
        )
        if label:
            x, align = (self.left + self.w, "end") if at == "right" else (self.left + 8, "start")
            self.c.text(x, h - 14, label, colour, align)

    def band(self, x1, x2, role, name=""):
        """A strip of time, as high as the axes."""
        self.c.note(self.panel, "band", name or role, x1, "", x2)
        self.c.rect(self.x(x1), self.top, self.x(x2) - self.x(x1), self.h, role, True, False)

    def dots(self, points, role, size=6, name=""):
        for px, py in points:
            self.c.note(self.panel, "dot", name or role, px, py)
            self.c.add(
                "circle",
                cx=self.x(px),
                cy=self.y(py),
                r=size,
                fill=f"[{role}.fill]",
                stroke=f"[{role}.line]",
                stroke_width=1.5,
            )

    def crosses(self, points, size=7):
        """Dropped packets."""
        for px, py in points:
            self.c.note(self.panel, "cross", "dropped", px, py)
            a, b = round(self.x(px), 1), round(self.y(py), 1)
            self.c.add(
                "path",
                d=f"M{a - size} {b - size}L{a + size} {b + size}M{a - size} {b + size}L{a + size} {b - size}",
                stroke="[dropped]",
                stroke_width=3,
            )

    def label(self, px, py, s, colour="ink", align="start", dx=0, dy=0, halo=False):
        self.c.text(self.x(px) + dx, self.y(py) + dy, s, colour, align, halo)
