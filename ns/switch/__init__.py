"""Packet switches: several output queues behind a forwarding table.

`switch` has `SimplePacketSwitch`, with one FIFO queue per output. `fair` has
`FairPacketSwitch`, with a scheduler per output that shares the link among
classes of packets. `FairPacketSwitch` can be imported from either module.
"""
