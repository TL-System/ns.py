# Local socket proxies

`ProxyPacketGenerator` listens on localhost; `ProxySink` connects to a destination.
Connect their `out` attributes through ordinary wires, ports, and schedulers.
Use a **plain `simpy.Environment`**, as in `examples/real_traffic/proxy.py`, and
call both proxies' `close()` methods in a `finally` block. The polling process
already waits on wall sockets; adding a RealtimeEnvironment would add another
pacing mechanism. These components are small emulation adapters, not TCP protocol
models or a production proxy server. The docstring of the example gives the
commands that start a server, the proxy and a client.

## Payload and flow identity

A TCP receive yields a chunk of at most `packet_size` bytes. TCP is a byte stream:
application writes can be split or coalesced, so simulated packet boundaries do
not preserve application messages. UDP receives a whole IPv4 datagram, up to
65,535 bytes of receive capacity, regardless of `packet_size`; a smaller TCP
receive limit must not silently truncate UDP traffic. `Packet.size` is always
the actual payload length in bytes, which makes the simulated link's `8 * size /
rate_bps` serialization calculation account for real bytes. Protocol headers
are not included.

The listening proxy assigns increasing integer flow IDs to TCP connections and
UDP client `(address, port)` pairs. An ID does not depend on the client's port alone.
Return packets must preserve `flow_id`. The sink owns a separate connected socket
for every flow, including UDP, so replies from the destination retain the correct
identity. UDP address associations and sockets remain until explicit shutdown;
UDP has no EOF signal and this adapter does not add inactivity expiry.

`payload=None` is the TCP EOF marker. It closes the entire flow and is excluded
from sink application-byte/packet statistics. An empty UDP payload `b""` is a
valid datagram, is forwarded, and counts as a zero-byte data packet. TCP half-close
is not supported: client EOF closes its return path even if the server still has
responses in flight. A server EOF is also forwarded as a close marker. Closed TCP IDs are retained
until proxy shutdown: later packets still in the simulated path cannot reopen
the flow after EOF, a close marker, or a socket error. UDP IDs are not retired.

Simulated loss or reordering of TCP chunks is not repaired: bytes would be missing
from the stream. A proxy also reads as fast as the application writes, so a long
queue forms in front of a slow link. With `tcp`, therefore, give the simulated path
no loss and no limit on its queues. Use the modeled TCP generator and receiver to
study loss recovery, or `udp`, where applications expect loss.

## Timing and shutdown

Proxy-created packets carry **absolute `time.monotonic()` seconds** in
`packet.realtime`; ordinary packet timestamps remain simulation seconds. At
`put()`, the adapter computes a wall deadline as `packet.realtime + max(0,
env.now - packet.time)`. This prevents delivery before the packet's simulated
path delay has elapsed on the real clock. A normal `Packet` with its default
`realtime=0` is immediately due. Callers supplying `realtime` must use the same
absolute monotonic convention, rather than time relative to one proxy's creation.
The convention works when the two proxies start at different wall times.

The existing SimPy process polls sockets and drains a deadline heap. Equal
send deadlines retain insertion order, and deadlines within a flow cannot move
backwards: accepted data stays ahead of a later close marker.

In each round a proxy waits at most 1 ms for a socket (`poll_interval`), then reads
everything that has arrived, for at most another 1 ms. Meanwhile simulation time
stands still. Then it catches up with the wall time since `env.run()` began, and it
never runs ahead. So a simulated link has the rate you gave it, also for real
applications: 4 MB over an 8 Mbit/s link take 4 seconds. This is approximate
emulation, not nanosecond real-time scheduling. Expect a few milliseconds of extra
delay, and more if the simulation cannot keep up with heavy traffic. Run all proxy
methods on the simulation thread.

An application may read slowly, or stop for a while, like a browser with a paused
video. TCP bytes that it has not taken yet wait in memory, in order, and the other
flows go on. If the other end closes meanwhile, the flow closes after its last byte.
There is no limit on these bytes, and nothing tells the sender to slow down.

A TCP send or receive error closes that flow, cancels its queued work, and emits a
close marker. If the server cannot be reached, the proxy issues a
Python warning and closes that client's connection. The other flows and later
clients are not affected. A one-second timeout bounds connecting after address resolution;
system hostname resolution itself is outside that bound. For bounded local runs,
use a numeric loopback destination and an explicitly configured local server.

`close()` is idempotent: it immediately closes owned descriptors, clears UDP
associations and retired TCP IDs, and cancels all queued sends. Later `put()` calls do nothing. The
SimPy polling process terminates at its next scheduled wakeup; no background
threads or timer callbacks exist. Stopping `env.run()` alone does not close
sockets, which is why the example uses `finally`. Socket resources grow with
active flows; this adapter adds no admission limits or server framework.

`ProxySink` reuses `PacketSink` for simulated arrivals. By default it keeps only the
packet and byte counters, keyed by `packet.src`. Pass `rec_waits` or `rec_arrivals` to
record more. Arrivals are gaps between packets unless `absolute_arrivals=True`.
`rec_flow_ids=True` uses the flow ID as the key. These statistics describe arrival at the
simulated sink, including payloads whose real delivery fails or is discarded after TCP
closure; they are not proof of remote application consumption. Days has no real-socket
counterpart, so proxy validation uses bounded local sockets and independent invariants
rather than a claimed cross-simulator match.
