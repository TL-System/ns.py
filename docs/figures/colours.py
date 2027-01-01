"""The colours of all figures in the documentation of Days and of ns.py.

This file is the same in both repositories, and theme.R has the same values for
the plots. A colour has one meaning in both books: packets of the first flow are
blue in every figure. Each colour has a value for the light theme and one for
the dark theme. There are seven pale fills, each with one stronger colour for
lines and letters, and a few neutral colours. Do not add others.
"""

# light, dark
NEUTRAL = {
    "bg": ("#ffffff", "#0e1314"),
    "soft": ("#e9eeec", "#1e2729"),
    "ink": ("#12181a", "#eaf0ee"),
    "quiet": ("#5b676a", "#93a09e"),
    "line": ("#9aa6a4", "#616e71"),
}
FILL = {
    "blue": ("#aed6f1", "#2f5675"),
    "purple": ("#d8bfd8", "#5f4464"),
    "yellow": ("#f8e3a8", "#62521f"),
    "green": ("#c9ebd8", "#2c5f4b"),
    "red": ("#f6d6d2", "#693c42"),
    "orange": ("#ffdab9", "#76502f"),
    "violet": ("#dcdcf5", "#45456e"),
}
STRONG = {
    "blue": ("#3f73a8", "#8fb8e6"),
    "purple": ("#80508a", "#d0a6d6"),
    "yellow": ("#85660f", "#dcc37c"),
    "green": ("#357766", "#86c9b3"),
    "red": ("#b23a2e", "#f08a7e"),
    "orange": ("#a85a20", "#e8ad7e"),
    "violet": ("#6462a8", "#b4b4ea"),
}

# What they mean. The parts of a network have a neutral outline.
PARTS = {
    "host": "red",  # hosts and real programs, in the pale red
    "switch": "green",  # switches, their ports and schedulers
    "flow1": "blue",  # packets of the first flow
    "flow2": "purple",
    "flow3": "yellow",
    "flow4": "green",
    "queue": "violet",
    "marked": "orange",
    "paused": "orange",
}
# The engines and the programs have an outline in their colour, as in the plots of measured times.
PROGRAMS = {
    "days": "blue",  # programs of Days as a whole
    "multicore": "green",
    "cuda": "purple",
    "metal": "violet",
    "nspy": "yellow",
    "guard": "green",  # LeanGuard, and ACCEPT
    "refused": "red",  # REJECT
}

# Lines of a plot, and arrows and letters that belong to a thing: light, dark.
CURVES = {
    **{name: STRONG[colour] for name, colour in PARTS.items() if name not in ("host", "switch")},
    "dropped": STRONG["red"],
    "proved": STRONG["green"],
    "ack": NEUTRAL["quiet"],  # every reply: ACK, NACK, CNP
    "link": NEUTRAL["line"],
    "ink": NEUTRAL["ink"],
    "quiet": NEUTRAL["quiet"],
}


def palette(theme):
    """For each role: the line, the pale fill, and the fill of a small mark."""
    t = {name: colours[theme] for name, colours in NEUTRAL.items()}
    found = {
        "ink": (t["ink"],) * 3,
        "plain": (t["quiet"], t["soft"], t["line"]),
        "empty": (t["quiet"], t["bg"], t["bg"]),
        "ack": (t["quiet"], t["soft"], t["soft"]),
        "link": (t["line"], t["soft"], t["soft"]),
        "serial": (t["quiet"], t["soft"], t["quiet"]),
    }
    for role, colour in PARTS.items():
        found[role] = (t["quiet"], FILL[colour][theme], FILL[colour][theme])
    for role, colour in PROGRAMS.items():
        line = STRONG[colour][theme]
        found[role] = (line, FILL[colour][theme], line)
    return found, t
