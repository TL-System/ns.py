"""The colours of all figures in the documentation of Days and of ns.py.

This file is the same in both repositories. A colour has one meaning in both
books: packets of the first flow are blue in every figure. Each colour has a
value for the light theme and one for the dark theme.
"""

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
    "c2": ("#ffe88d", "#896500"),
    "c3": ("#9fbb55", "#365800"),
    "c4": ("#a08ff3", "#6b56bd"),
    "c5": ("#8fe8ea", "#04707a"),
    "c6": ("#df7cb8", "#6f1868"),
    "c7": ("#b4d3ff", "#0c4a9c"),
    # Not in globals.css: events of a packet and of a link.
    "c-marked": ("#ffb066", "#a85208"),
    "c-paused": ("#dcc3a8", "#5b4026"),
    "c-ack": ("#c9d1d0", "#3a4547"),
    "c-link": ("#e3e8e7", "#232c2e"),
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
    "flow1": "c7",  # packets of the first flow
    "flow2": "c6",
    "flow3": "c2",
    "flow4": "c5",
    "queue": "c4",
    "marked": "c-marked",
    "paused": "c-paused",
    "ack": "c-ack",  # every reply: ACK, NACK, CNP
    "link": "c-link",
}

# Lines of a plot, and arrows and letters that belong to a thing: light, dark. The
# fills above are too pale for a thin line.
CURVES = {
    "flow1": ("#4f8fd0", "#86bdf5"),
    "flow2": ("#a5528f", "#e39ad0"),
    "flow3": ("#8a8a12", "#dedb6a"),
    "flow4": ("#38a3ab", "#93e6e8"),
    "queue": ("#7d6fd6", "#8f80f5"),
    "marked": ("#dd6a10", "#f79a4b"),
    "dropped": TOKENS["no"],
    "paused": ("#7a5230", "#cfa27c"),
    "ack": ("#414b4e", "#b9c4c2"),
    "link": ("#9aa6a4", "#616e71"),
    "ink": TOKENS["ink"],
    "quiet": TOKENS["ink3"],
}


def mix(a, share, b):
    """A colour with this share of `a`, and the rest of `b`."""
    pairs = zip(bytes.fromhex(a[1:]), bytes.fromhex(b[1:]), strict=True)
    return "#" + "".join(f"{round(x * share + y * (1 - share)):02x}" for x, y in pairs)


def palette(theme):
    """For each role: the line, the pale fill, and the fill of a small mark."""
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
