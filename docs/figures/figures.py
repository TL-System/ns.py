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
    lost,
    mark,
    packet,
    queue,
    rule,
    step,
    text,
    tile,
    token,
    width,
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


def switch_port(E):
    """One output of a switch, and where each mechanism of chapter 3 acts."""
    tile(E, 130, 96, 400, 168, "switch")
    for y, role, count in ((146, "flow1", 4), (214, "flow2", 2)):
        queue(E, 250, y, [role] * count, places=6, marked=(3,) if count == 4 else ())
        arrow(E, 326, y, 386, 180 + (y - 180) * 0.35)
    tile(E, 390, 150, 120, 60, "plain", "scheduler")
    link(E, 534, 180, WIDTH, 180, w=8)
    packet(E, 606, 180, "flow1")
    packet(E, 22, 180, "flow2")
    arrow(E, 44, 180, 126, 180)
    for x, tx, name in ((146, 78, "drop or trim"), (250, 250, "mark"), (450, 450, "choose")):
        text(E, tx, 30, name)
        arrow(E, tx, 46, x, 92 if x == 146 else 122 if x == 250 else 146, MUTED)
    bend(E, [(250, 268), (250, 300), (30, 300), (30, 206)], CURVE["paused"])
    text(E, 360, 300, "pause, or give no credit", CURVE["paused"])


def drr(E):
    """Four visits of deficit round robin. A token stands for 500 bytes."""
    visits = (
        ("flow1", "class 0", 0, 3, 1),
        ("flow2", "class 1", 0, 6, 3),
        ("flow1", "class 0", 1, 3, 2),
        ("flow2", "class 1", 0, 6, 1),
    )
    w, gap = 152, 24
    for k, (role, name, kept, grant, sent) in enumerate(visits):
        x = k * (w + gap)
        step(E, x + 14, 14, k + 1)
        text(E, x + 88, 14, name)
        tile(E, x, 38, w, 66, role)
        total = kept + grant
        for i in range(total):
            token(E, x + w / 2 + (i - (total - 1) / 2) * 22, 71, 17)
        arrow(E, x + w / 2, 108, x + w / 2, 142)
        for i in range(sent):
            packet(E, x + w / 2 + (i - (sent - 1) / 2) * 44, 162, role, 38, 24)
        left = total - 2 * sent
        text(E, x + w / 2, 198, "queue empty" if k == 3 else f"keeps {left * 500}", MUTED)
        if k < 3:
            arrow(E, x + w + 3, 71, x + w + gap - 3, 71)


def finish_tags(E):
    """The finish tags of eight packets under WFQ, and the order that they give."""
    x0, unit = 92, 140 / 8000
    order = {"flow1": (2, 5, 7, 8), "flow2": (1, 3, 4, 6)}
    for y, role, bits in ((30, "flow1", 8000), (90, "flow2", 4000)):
        text(E, 0, y, f"class {role[-1] == '2':d}", align="left")
        w = bits * unit
        for i, number in enumerate(order[role]):
            tile(E, x0 + i * w, y - 20, w, 40, role, str(number), radius=0)
    rule(E, x0, 126, x0 + 32000 * unit, 126, MUTED)
    for tag in range(0, 32001, 8000):
        rule(E, x0 + tag * unit, 126, x0 + tag * unit, 134, MUTED)
        text(E, x0 + tag * unit, 150, str(tag), MUTED)
    text(E, x0 + 280, 180, "finish tag")


def token_bucket(E):
    """A burst of four packets at a shaper and at a meter."""
    x0, second = 330, 130
    for y, name, times, words in (
        (64, "shaper", (0, 0, 1, 2), None),
        (190, "meter", (0, 0, 0, 0), ("green", "green", "yellow", "red")),
    ):
        for i in range(4):
            packet(E, 14 + i * 24, y, "flow1", 20, 18)
        arrow(E, 108, y, 142, y)
        tile(E, 146, y - 46, 132, 92, "switch")
        text(E, 212, y - 24, name)
        for i in range(2):
            token(E, 196 + i * 32, y + 14, 22)
        rule(E, x0 - 20, y + 30, WIDTH, y + 30, MUTED)
        if words:
            for i, word in enumerate(words):
                packet(E, x0 + 4 + i * 88, y + 10, "flow1", 30, 22)
                text(E, x0 + 4 + i * 88, y - 20, word)
        else:
            for i, time in enumerate(times):
                packet(E, x0 + time * second + (i == 1) * 34, y + 10, "flow1", 30, 22)
            for time in range(3):
                text(E, x0 + time * second, y + 50, f"{time} s", MUTED)
    text(E, x0 + 132, 240, "all at 0 s", MUTED)
    text(E, 212, 128, "1 token a second")


def trimming(E):
    """A packet that finds no room, without and with trimming, over time."""
    lanes = ("sender", "switch", "receiver")
    for top, title, trim in ((0, "dropped", False), (246, "trimmed", True)):
        ys = [top + 52 + k * 62 for k in range(3)]
        text(E, 0, top + 12, title, align="left")
        for y, name in zip(ys, lanes, strict=True):
            text(E, 0, y, name, align="left")
            rule(E, 96, y, WIDTH, y, CURVE["link"], w=4)
        a, b, c = ys
        packet(E, 120, a, "flow1", 30, 22)
        arrow(E, 130, a + 14, 168, b - 16)
        if trim:
            packet(E, 184, b, "flow1", header=True, h=22)
            arrow(E, 192, b + 14, 228, c - 16)
            packet(E, 240, c, "flow1", header=True, h=22)
            bend(E, [(252, c - 14), (326, a + 14)], CURVE["ack"])
            text(E, 318, c - 22, "NACK", CURVE["ack"])
            at, note = 350, "one round trip"
        else:
            lost(E, 184, b, 30, 22)
            at, note = 570, "waits for the timeout"
        packet(E, at, a, "flow1", 30, 22, again=True)
        arrow(E, at + 10, a + 16, at + 42, b - 16)
        packet(E, at + 54, b, "flow1", 30, 22)
        arrow(E, at + 64, b + 14, at + 86, c - 16)
        packet(E, at + 90 - (not trim) * 4, c, "flow1", 30, 22)
        arrow(E, 142, a - 22, at - 22, a - 22, MUTED, both=True)
        text(E, (120 + at) / 2 + 20, a - 40, note, MUTED)


def pfc(E):
    """PAUSE goes back while packets are still on their way."""
    tile(E, 0, 40, 130, 110, "switch", "sender")
    tile(E, 400, 20, 280, 150, "switch")
    text(E, 540, 42, "slow queue")
    link(E, 134, 95, 396, 95, w=8)
    packet(E, 220, 95, "flow1", 36, 24)
    packet(E, 310, 95, "flow1", 36, 24)
    w, x0 = 48, 420
    for k in range(5):
        tile(E, x0 + k * w, 72, w, 46, "empty" if k > 2 else "paused", radius=0)
        if k > 2:
            packet(E, x0 + (k + 0.5) * w, 95, "flow1", 34, 24)
    for x1, x2, name in ((x0, x0 + 3 * w - 4, "headroom"), (x0 + 3 * w + 4, x0 + 5 * w, "XOFF")):
        rule(E, x1, 130, x2, 130, w=3)
        text(E, (x1 + x2) / 2, 148, name)
    bend(E, [(540, 174), (540, 212), (65, 212), (65, 154)], CURVE["paused"])
    text(E, 300, 194, "PAUSE", CURVE["paused"])


def credits_(E):
    """Four credits: in the pool, on the way with a packet, or with one that waits."""
    tile(E, 0, 20, 160, 130, "switch")
    text(E, 80, 42, "sender")
    tile(E, 480, 20, 200, 130, "switch")
    text(E, 580, 42, "next queue")
    for i in range(4):
        tile(E, 20 + i * 30, 72, 30, 40, "empty", radius=0)
    token(E, 125, 92, 20)
    text(E, 80, 130, "1 left")
    link(E, 164, 92, 476, 92, w=8)
    for x in (260, 380):
        packet(E, x, 92, "flow1", 46, 30)
        token(E, x, 92, 18)
    text(E, 320, 130, "2 on the way")
    for i in range(4):
        tile(E, 500 + i * 40, 72, 40, 40, "empty", radius=0)
    packet(E, 640, 92, "flow1", 34, 28)
    token(E, 640, 92, 18)
    text(E, 580, 130, "1 waits")
    bend(E, [(580, 154), (580, 200), (80, 200), (80, 154)], CURVE["flow3"])
    token(E, 330, 200, 20)
    text(E, 330, 226, "comes back when the packet goes on")


def two_levels(E):
    """Two groups of two flows behind two levels of schedulers."""
    flows = (("video a", 3), ("video b", 1), ("mail a", 1), ("mail b", 1))
    ys = (24, 86, 168, 230)
    for k, (y, (name, weight)) in enumerate(zip(ys, flows, strict=True)):
        text(E, 0, y, name, align="left")
        queue(E, 146, y, [f"flow{k + 1}"] * 4, places=5)
        target = 55 if k < 2 else 199
        arrow(E, 210, y, 296, target + (y - target) * 0.5)
        text(E, 252, y + (-4 if k % 2 == 0 else 6) + (24 if k % 2 else -20) * 0.6, str(weight))
    for y, name, weight in ((55, "video", 2), (199, "mail", 1)):
        tile(E, 300, y - 34, 110, 68, "switch", name)
        arrow(E, 414, y, 486, 127 + (y - 127) * 0.35)
        text(E, 454, y + (4 if y < 127 else -4), str(weight))
    tile(E, 490, 84, 90, 86, "switch", "link")
    link(E, 584, 127, WIDTH, 127, w=8)
    bend(E, [(535, 174), (535, 290), (146, 290), (146, 252)], CURVE["queue"])
    text(E, 340, 312, "the place in the port is free when the packet has been sent")


def adaptive(E):
    """Four outputs of a switch: two drawn, one remembered, and the shortest wins."""
    tile(E, 120, 0, 420, 250, "switch")
    packet(E, 26, 125, "flow1", 34, 24)
    arrow(E, 52, 125, 116, 125)
    rows = ((3, "drawn"), (1, ""), (2, "drawn"), (5, "chosen before"))
    for k, (count, note) in enumerate(rows):
        y = 34 + k * 60
        queue(E, 440, y, ["flow2"] * count, places=6, w=26, h=36)
        if note:
            text(E, 342, y, note, align="right")
        link(E, 544, y, WIDTH, y, w=6)
        if k == 2:
            packet(E, 600, y, "flow1", 34, 24)
            arrow(E, 130, 127, 280, 151, CURVE["flow1"])


def timeline(E, top, title, sends, replies, width=WIDTH, notes=()):
    """A sender above a receiver over time.

    `sends` has for each packet x, its number, and a word: "", "lost", "again" or "thrown"
    (the receiver does not keep it). `replies` has x at the receiver and the text.
    """
    a, b, slope = top + 50, top + 150, 46
    text(E, 0, top + 10, title, align="left")
    for y, name in ((a, "sender"), (b, "receiver")):
        text(E, 0, y, name, align="left")
        rule(E, 96, y, width, y, CURVE["link"], w=4)
    for x, number, kind in sends:
        again = "again" in kind
        packet(E, x, a, "flow1", 28, 26, again=again)
        text(E, x, a, str(number))
        if "lost" in kind:
            arrow(E, x + 6, a + 16, x + 13, a + 28, CURVE["dropped"])
            lost(E, x + 17, a + 42, 24, 20)
            continue
        arrow(E, x + 6, a + 16, x + slope - 6, b - 16)
        if "thrown" in kind:
            lost(E, x + slope, b, 26, 24)
        else:
            packet(E, x + slope, b, "flow1", 28, 26)
            text(E, x + slope, b, str(number))
    for x, name in replies:
        arrow(E, x + 4, b - 18, x + slope, a + 18, CURVE["ack"], dashed=True)
        text(E, x, b + 30, name, CURVE["ack"])
    for x1, x2, name in notes:
        arrow(E, x1, a - 26, x2, a - 26, MUTED, both=True)
        text(E, (x1 + x2) / 2, a - 42, name, MUTED)


def tcp_loss(E):
    """Three duplicate ACKs, and a timeout."""
    timeline(
        E, 0, "three duplicate ACKs",
        [(120, 1, ""), (160, 2, "lost"), (200, 3, ""), (240, 4, ""), (280, 5, ""), (390, 2, "again")],
        [(166, "2"), (246, "2"), (286, "2"), (326, "2"), (436, "6")],
    )  # fmt: skip
    timeline(
        E, 220, "nothing more to send",
        [(120, 1, ""), (160, 2, "lost"), (560, 2, "again")],
        [(166, "2"), (606, "3")],
        notes=[(212, 560, "timeout, at least 1 s")],
    )  # fmt: skip


def go_back_n(E):
    """Everything after the lost packet is thrown away and sent again."""
    timeline(
        E, 0, "Go-back-N", [(120, 1, ""), (160, 2, "lost"), (200, 3, "thrown"), (240, 4, "thrown"),
                   (280, 5, "thrown"), (330, 2, "again"), (370, 3, "again"), (410, 4, "again"),
                   (450, 5, "again")],
        [(166, "ACK"), (246, "NACK 2"), (496, "ACK")],
    )  # fmt: skip


def selective(E):
    """The receiver keeps what comes after the gap, and one packet is sent again."""
    timeline(
        E, 0, "selective recovery", [(120, 1, ""), (160, 2, "lost"), (200, 3, ""), (240, 4, ""), (280, 5, ""),
                   (500, 2, "again")],
        [(166, "ACK"), (246, "has 3"), (286, "4"), (326, "5"), (546, "ACK")],
        notes=[(212, 500, "timeout")],
    )  # fmt: skip


def hierarchical(E):
    """Three phases on two servers with two GPUs each: inside, between, inside."""
    for k, (title, note) in enumerate(
        (("1. inside", "add up"), ("2. between", "add up, then share"), ("3. inside", "share"))
    ):
        x = k * 240
        text(E, x + 100, 10, title)
        for s in range(2):
            left = x + s * 120
            tile(E, left, 32, 80, 168, "host")
            for g in range(2):
                tile(E, left + 16, 46 + g * 88, 48, 52, f"flow{2 * s + g + 1}", str(2 * s + g))
            if k != 1:
                arrow(E, left + 40, 102, left + 40, 130, both=True)
        if k == 1:
            for g in range(2):
                arrow(E, x + 68, 72 + g * 88, x + 132, 72 + g * 88, both=True)
        text(E, x + 100, 222, note, MUTED)
    text(E, 40, 256, "server 0", MUTED)
    text(E, 160, 256, "server 1", MUTED)


def twins(E):
    """One scenario, two programs, and three files of each that are equal."""
    tile(E, 0, 88, 120, 84, "plain", "scenario")
    for y, role, name, note in (
        (44, "days", "Days", "in Rust"),
        (216, "nspy", "ns.py", "in Python"),
    ):
        tile(E, 190, y - 40, 130, 80, role, f"{name}\n{note}")
        arrow(E, 124, 130 + (y - 130) * 0.3, 186, y)
        arrow(E, 324, y, 372, y)
    for k, name in enumerate(("departures", "arrivals", "packets")):
        x = 376 + k * 104
        for y, role in ((44, "days"), (216, "nspy")):
            tile(E, x, y - 34, 92, 68, role)
            for line in range(4):
                rule(
                    E,
                    x + 14,
                    y - 18 + line * 12,
                    x + (76 if line % 2 else 60),
                    y - 18 + line * 12,
                    MUTED,
                )
        text(E, x + 46, 130, "=", align="center")
        text(E, x + 46, 274, name, MUTED)


def first(E):
    """A network at one moment, and what one can ask about it."""
    hosts = ((92, "flow1", "host a"), (252, "flow2", "host b"))
    for y, role, name in hosts:
        tile(E, 0, y - 34, 100, 68, "host", name)
        link(E, 104, y, 196, 172 + (y - 172) * 0.34)
        for k in range(2):
            x = 124 + k * 40
            packet(E, x, y + (172 - y) * 0.66 * (x - 104) / 92, role, 26, 20)

    tile(E, 200, 86, 212, 172, "switch")
    text(E, 306, 108, "switch")
    queue(
        E, 306, 160, ["flow1", "flow2", "flow2", "flow1", "flow2", "flow1", "flow2"], places=7,
        marked=(5,), w=24, h=38,
    )  # fmt: skip
    lost(E, 236, 222, 28, 22)
    text(E, 260, 222, "no room", CURVE["dropped"], align="left")

    for k, (y, role) in enumerate(((92, "flow1"), (252, "flow2"))):
        link(E, 416, 172 + (y - 172) * 0.34, 462, y)
        tile(E, 466, y - 26, 62, 52, "switch")
        link(E, 532, y, 592, 172 + (y - 172) * 0.34)
        packet(E, 562, (y + 172 + (y - 172) * 0.34) / 2, role, 26, 20, marked=k == 1)
    tile(E, 596, 126, 84, 92, "host", "host c")
    bend(E, [(638, 222), (638, 312), (50, 312), (50, 290)], CURVE["ack"], dashed=True)
    for x in (200, 400, 560):
        packet(E, x, 312, "ack", 18, 16)
    text(E, 220, 346, "replies", CURVE["ack"])

    for x, y, number, question, align in (
        (0, 14, 5, "How fast may they send?", "left"), (306, 14, 3, "Who goes first?", "left"),
        (516, 14, 4, "Which way?", "left"), (680, 346, 1, "When does it arrive?", "right"),
    ):  # fmt: skip
        left = x if align == "left" else x - width(question) - 36
        step(E, left + 14, y, number)
        text(E, left + 34, y, question, align="left")


def signals(E):
    """What a packet tells about a full queue, for each family of senders."""
    rows = (
        ("lost", "lost", "Reno, CUBIC, Go-back-N"),
        ("marked", "marked", "DCTCP, DCQCN, NSCC"),
        ("late", "late", "Swift, Falcon, BBR, NSCC"),
        ("stamped", "with the load of the link", "HPCC"),
        ("cut", "only its headers", "selective recovery, NSCC"),
    )
    for k, (kind, name, who) in enumerate(rows):
        y = 22 + k * 62
        packet(E, 14, y, "flow1", 28, 22)
        arrow(E, 34, y, 62, y)
        tile(E, 66, y - 22, 116, 44, "switch")
        queue(E, 124, y, ["flow2"] * 4, w=23, h=28)
        arrow(E, 186, y, 214, y)
        if kind == "lost":
            lost(E, 236, y, 28, 22)
        elif kind == "cut":
            packet(E, 236, y, "flow1", header=True, h=22)
        elif kind == "late":
            for i in range(3):
                rule(E, 220 + i * 7, y - 8, 220 + i * 7, y + 8, MUTED)
            packet(E, 256, y, "flow1", 28, 22)
        else:
            packet(E, 236, y, "flow1", 28, 22, marked=kind == "marked")
            if kind == "stamped":
                mark(E, 228, y, "queue", 7, 22)
                mark(E, 236, y, "queue", 7, 22)
        text(E, 284, y, name, align="left")
        text(E, WIDTH, y, who, MUTED, align="right")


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
    "first": first,
    "one-packet": one_packet,
    "components": components,
    "shared-buffer": shared_buffer,
    "limits": limits,
    "network": network,
    "link-time": link_time,
    "emulation": emulation,
    "switch-port": switch_port,
    "drr": drr,
    "finish-tags": finish_tags,
    "token-bucket": token_bucket,
    "trimming": trimming,
    "pfc": pfc,
    "credits": credits_,
    "two-levels": two_levels,
    "adaptive": adaptive,
    "signals": signals,
    "hierarchical": hierarchical,
    "twins": twins,
    "tcp-loss": tcp_loss,
    "go-back-n": go_back_n,
    "selective": selective,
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
