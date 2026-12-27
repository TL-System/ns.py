"""Packets, where they come from and where they end up.

`packet.py` defines a packet. The `*_generator.py` and `*_source.py` files, and
`constant.py`, create packets and hand each to `out.put`. The `*_sink.py` files
receive them: a sink records arrivals, and may send replies back.
"""
