"""ns.py, a discrete-event network simulator in Python, built on SimPy.

"Discrete-event" means that simulated time jumps from one event, such as the
arrival of a packet, to the next. A network is put together from small
components: each takes packets through `put(packet)` and passes them on to
whatever its `out` attribute holds. Times are in seconds, link rates in
bits/second and sizes in bytes.

The smallest complete simulation has a source, a port and a sink:

    import simpy

    from ns.packet.dist_generator import DistPacketGenerator
    from ns.packet.sink import PacketSink
    from ns.port.port import Port

    env = simpy.Environment()

    # A packet of 1000 bytes every second, until second 3.
    source = DistPacketGenerator(env, "source", lambda: 1.0, lambda: 1000, finish=3)

    # At 8000 bits/s, sending 1000 bytes takes one second.
    port = Port(env, rate=8000)
    sink = PacketSink(env)
    source.out, port.out = port, sink

    env.run()
    print(sink.arrivals[0])  # [1.0, 2.0, 3.0]

The packages, in an order in which a newcomer can read them:

- `packet`: the packet, the sources that create packets and the sinks that
  receive them, including the TCP and RoCE senders and receivers.
- `port`: an output port with a buffer and a rate, the wire behind it, a port
  with random early drops (RED), and a monitor that samples a port.
- `scheduler`: ports that choose which waiting packet to send next, and marking
  and flow control.
- `shaper`: token buckets that hold packets back to a chosen rate.
- `demux`: picking one of several outputs for each packet.
- `switch`: packet switches, made of a demultiplexer and one port or scheduler
  per output.
- `host`: the network card that the flows of one host share.
- `flow`: what a flow is, and the congestion control that sets how fast it may
  send.
- `topos`: network topologies, routes through them, and `Network`, which turns
  a graph into running hosts, switches and links.
- `collectives`: the message patterns of parallel computing, such as AllReduce,
  run over a `Network`.
- `utils`: timing, timers, recording of traces and other helpers.
"""

# The same number as in pyproject.toml. scripts/check_wheel.py checks that the
# built package and this agree.
__version__ = "0.6.0"
