"""Flows, and the congestion controllers that decide how fast their senders may send.

A flow is a description of traffic from one host to another (`flow`). A controller only does the
arithmetic of congestion control. It schedules no events and sends no packets: a sender, mostly in
`ns/packet/`, tells it what happened and reads back a window (bytes in flight allowed) or a rate.

`cc` holds what the TCP controllers share, and Reno. `cubic` and `dctcp` are the other TCP
controllers. `dcqcn`, `hpcc` and `swift` belong to senders for data center networks.
"""
