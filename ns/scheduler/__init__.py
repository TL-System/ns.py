"""Packet schedulers: the sending side of a link with several waiting lines.

`base` has the service loop that they share. The disciplines, which decide which
packet goes next, are in `fifo` (arrival order), `sp` (static priority), `wrr`
(weighted round robin), `drr` (deficit round robin), `wfq` (weighted fair
queueing) and `virtual_clock` (VirtualClock).

`ecn` marks packets when a queue grows. `pfc` (priority flow control) and
`credit` (credit flow control) stop a sender before a queue overflows. `monitor`
samples the queues while a simulation runs.
"""
