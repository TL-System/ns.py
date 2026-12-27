"""Output ports and links.

A port (`port.py`) holds packets and sends them one at a time at the link rate.
A wire (`wire.py`) delays or loses them on their way to the next node.
`red_port.py` adds early random drops to a port, and `monitor.py` samples how
full a port is.
"""
