"""Bridge local application sockets to packets in a plain SimPy environment.

A real client program connects to `ProxyPacketGenerator`, which turns the bytes
it receives into packets. These cross a simulated network to a `ProxySink`
(`proxy_sink.py`), which hands the bytes to a real server. Replies take the way
back. So real traffic experiences the delays of the simulated network.

There are two clocks. Simulation time is `env.now`. Wall time is real time, read
with `time.monotonic()`. The polling loop keeps simulation time in step with
wall time, and a packet is not handed to an application until as much wall time
has passed as the simulated network took. See
`docs/content/docs/emulation.mdx`.

`_ProxyIO` holds what both ends share.
"""

import heapq
import socket
import time
from collections.abc import Generator, Hashable
from select import select
from typing import Any

import simpy

from ns.packet.packet import Packet


class _ProxyIO:
    """Small shared polling/lifetime machinery; all work stays on the SimPy thread."""

    # The number of packets created so far, which also numbers them.
    _packet_id: int

    # Seconds: the longest wait for a socket, during which nothing else happens in
    # the simulation. It limits how exact the times of real packets can be.
    poll_interval = 0.001

    # Bytes: receive a whole IPv4 datagram, never truncate.
    udp_receive_size = 65535

    # Seconds: bounds connecting to the server, and sending a UDP datagram.
    socket_timeout = 1.0

    # Each subclass says which sockets to read, what to do when one has data,
    # and how to deliver a packet to its application.

    def _inputs(self) -> list[socket.socket]:
        raise NotImplementedError

    def _receive(self, sock: socket.socket) -> None:
        raise NotImplementedError

    def send_to_app(self, packet: Packet) -> None:
        raise NotImplementedError

    def _init_io(
        self,
        env: simpy.Environment,
        element_id: Hashable,
        packet_size: int,
        protocol: str,
        debug: bool,
    ) -> None:
        """Set up the state that both proxies share."""
        if protocol not in ("tcp", "udp"):
            raise ValueError("Protocol should be either 'tcp' or 'udp'.")
        if not isinstance(packet_size, int) or packet_size <= 0:
            raise ValueError("packet_size must be a positive integer receive limit.")
        self.env = env
        self.element_id = element_id

        # The most bytes one TCP receive takes, and so one packet carries.
        self.packet_size = packet_size
        self.protocol = protocol
        self.debug = debug

        # Where packets go next.
        self.out: Any = None

        # Both clocks at the start, in seconds, to compare them later. `run` sets
        # them again when the simulation begins.
        self.init_realtime = time.monotonic()
        self._init_simtime = env.now

        # Socket (or UDP client address) to flow ID, and flow ID to socket.
        self.flow_ids: dict[Hashable, Hashable] = {}

        # Socket adapters in tests can supply only the operations exercised.
        self.sockets: dict[Hashable, Any] = {}

        # TCP bytes that an application has not taken yet, by flow ID, and the
        # flows to close once these bytes are sent.
        self._unsent: dict[Hashable, bytearray] = {}
        self._ending: set[Hashable] = set()

        # TCP flows that have ended and must not come back.
        self._retired_flows: set[Hashable] = set()
        self.closed = False

        # Packets waiting for their wall time: a heap of (wall deadline in
        # seconds, order of arrival, packet), earliest first.
        self._pending: list[tuple[float, int, Packet]] = []
        self._send_id = 0

        # The latest deadline of each flow.
        self._last_deadline: dict[Hashable, float] = {}

    def _emit(self, flow_id: Hashable, payload: bytes | None) -> None:
        """Turn what a socket delivered into a packet and send it into `out`."""

        # Bytes, not the receive buffer limit, determine link serialization time.
        # None denotes TCP EOF; b"" remains a valid, empty UDP datagram.
        self._packet_id += 1
        packet = Packet(
            self.env.now,
            len(payload) if payload is not None else 0,
            self._packet_id,
            realtime=time.monotonic(),
            src=self.element_id,
            flow_id=flow_id,
            payload=payload,
        )

        if self.debug:
            print(
                f"{self.element_id}: flow {flow_id}, {packet.size} bytes "
                f"at simulation time {self.env.now}."
            )
        self.out.put(packet)

    def _close_flow(self, flow_id: Hashable) -> None:
        """Close a flow's socket and forget what was still to be sent on it."""

        # TCP IDs are lifetime-unique. Remember EOF/error closure even after
        # removing the socket: requests can still be traveling through SimPy.
        if self.protocol == "tcp":
            self._retired_flows.add(flow_id)
        sock = self.sockets.pop(flow_id, None)
        if sock is not None:
            self.flow_ids.pop(sock, None)
            sock.close()

        # Cancel queued sends belonging to the disconnected flow.
        self._pending = [entry for entry in self._pending if entry[2].flow_id != flow_id]
        heapq.heapify(self._pending)
        self._last_deadline.pop(flow_id, None)
        self._unsent.pop(flow_id, None)
        self._ending.discard(flow_id)

    def _disconnect(self, sock: socket.socket) -> None:
        """Close a socket's flow and, with TCP, tell the other end."""
        flow_id = self.flow_ids.get(sock)

        # A socket that is already closed has no flow ID any more.
        if flow_id is not None:
            self._close_flow(flow_id)
            if self.protocol == "tcp":
                self._emit(flow_id, None)

    def _write(self, flow_id: Hashable, payload: bytes = b"") -> None:
        """Send TCP bytes, as many as the application's socket takes right now.

        The socket of an application that reads slowly fills up. The other bytes
        then wait here, and the simulation goes on for everyone else.
        """
        sock = self.sockets[flow_id]
        unsent = self._unsent.pop(flow_id, bytearray())
        unsent += payload
        try:
            del unsent[: sock.send(unsent)]
        except BlockingIOError:
            pass  # The socket is full.
        except OSError:
            self._disconnect(sock)
            return

        if unsent:
            self._unsent[flow_id] = unsent
        elif flow_id in self._ending:
            self._close_flow(flow_id)

    def _end_flow(self, flow_id: Hashable) -> None:
        """Close a flow that the other end has closed, after its last bytes."""
        if flow_id in self._unsent:
            self._ending.add(flow_id)
        else:
            self._close_flow(flow_id)

    def remove_closed_sockets(self) -> None:
        """Retire every externally closed socket, including its queued work."""
        for sock in list(self.sockets.values()):
            if sock.fileno() == -1:
                self._disconnect(sock)

    def _schedule(self, packet: Packet) -> None:
        """Queue a packet that left the simulated network for real delivery."""
        if self.closed or packet.flow_id in self._retired_flows:
            return

        # Proxy packets carry absolute monotonic wall seconds, so the two ends
        # need not have been constructed at exactly the same wall-clock instant.
        # A normal Packet's default realtime=0 makes it immediately due.
        #
        # `packet.realtime` is the wall time at which the data was read from a
        # socket, and `env.now - packet.time` the simulated time it took to get
        # here. Their sum is the earliest wall time to deliver it.
        deadline = packet.realtime + max(0, self.env.now - packet.time)

        # Preserve put order within a flow, including a close after delayed data.
        deadline = max(deadline, self._last_deadline.get(packet.flow_id, deadline))
        self._last_deadline[packet.flow_id] = deadline
        self._send_id += 1
        heapq.heappush(self._pending, (deadline, self._send_id, packet))

        # It may be due already.
        self._flush()

    def _flush(self) -> None:
        """Deliver every queued packet whose wall deadline has passed."""
        while not self.closed and self._pending:
            if self._pending[0][0] > time.monotonic():
                break
            _, _, packet = heapq.heappop(self._pending)
            self.send_to_app(packet)

    def _poll(self, wait: float) -> bool:
        """Read and write every socket that is ready. Return whether one was.

        If none is ready, wait for one, but at most `wait` seconds.
        """
        inputs = self._inputs()
        if not inputs:
            # An idle sink has no sockets; empty select is not portable.
            time.sleep(wait)
            return False

        outputs = [self.sockets[flow_id] for flow_id in self._unsent]
        readable, writable, _ = select(inputs, outputs, [], wait)

        # Serving one socket can close another one in these lists.
        for sock in readable:
            if not self.closed and sock.fileno() != -1:
                self._receive(sock)
        for sock in writable:
            if sock in self.flow_ids:
                self._write(self.flow_ids[sock])
        return bool(readable or writable)

    def run(self) -> Generator[simpy.Event, Any]:
        """Poll the real sockets, and let simulation time follow wall time.

        Simulation time stands still while this process waits or reads. Then it
        catches up with the wall clock, and never runs ahead of it: a simulated
        link would otherwise seem faster to the applications than it is.
        """
        # Compare the clocks from here on, not from the constructor, because
        # building a large network takes time. All proxies start in the same
        # instant. The timeout of zero lets each read the clock before one waits.
        self.init_realtime = time.monotonic()
        self._init_simtime = self.env.now
        yield self.env.timeout(0)

        while not self.closed:
            self.remove_closed_sockets()
            self._flush()

            # Read everything that has arrived, which creates packets. With a
            # single read in each round, a fast link would wait for data. Stop
            # after one interval, so that a fast sender cannot stop the clock.
            busy = self._poll(self.poll_interval)
            stop = time.monotonic() + self.poll_interval
            while busy and not self.closed and time.monotonic() < stop:
                busy = self._poll(0)
            self._flush()

            # Simulated events happen during this step.
            elapsed = time.monotonic() - self.init_realtime
            yield self.env.timeout(max(0, self._init_simtime + elapsed - self.env.now))

    def close(self) -> None:
        """Cancel queued sends and close every owned socket; safe to call twice.

        The polling process exits at its next already scheduled wakeup. No
        background worker or timer can send after this method returns.
        """
        self.closed = True
        self._pending.clear()
        self._last_deadline.clear()
        self._unsent.clear()
        self._ending.clear()
        for sock in self.sockets.values():
            sock.close()
        self.sockets.clear()
        self.flow_ids.clear()
        self._retired_flows.clear()


class ProxyPacketGenerator(_ProxyIO):
    """Listen on localhost and forward received bytes through ``out.put``.

    ``packet_size`` limits a TCP receive; UDP receives always keep whole datagrams.
    Each TCP connection or UDP client address gets a lifetime-unique integer
    flow ID. Call ``close()`` in a finally block after running the environment.
    TCP EOF means full flow closure; TCP half-close is not emulated.
    """

    def __init__(
        self,
        env: simpy.Environment,
        element_id: str,
        listen_port: int = 3000,
        packet_size: int = 40960,
        protocol: str = "tcp",
        debug: bool = False,
    ) -> None:
        self._init_io(env, element_id, packet_size, protocol, debug)

        # The flow ID given out last.
        self.flow_id = 0
        self._packet_id = 0

        # For UDP: flow ID to the client's address, to send replies to.
        self.client_addresses: dict[Hashable, tuple[str, int]] = {}

        # The socket that clients reach: TCP connections are accepted on it, and
        # UDP datagrams arrive on it directly.
        kind = socket.SOCK_STREAM if protocol == "tcp" else socket.SOCK_DGRAM
        self.sock = socket.socket(socket.AF_INET, kind)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.settimeout(self.socket_timeout)
            self.sock.bind(("localhost", listen_port))
            if protocol == "tcp":
                self.sock.listen()
        except OSError:
            self.sock.close()
            raise
        self.action = env.process(self.run())

    @property
    def packets_sent(self) -> int:
        """Packets created so far, TCP end-of-stream markers included."""
        return self._packet_id

    def _inputs(self) -> list[socket.socket]:
        return [self.sock] + list(self.sockets.values())

    def on_tcp_accept(self) -> None:
        """Associate a new connection with an ID that cannot alias a prior flow."""
        sock, _ = self.sock.accept()
        sock.setblocking(False)
        self.flow_id += 1
        self.flow_ids[sock] = self.flow_id
        self.sockets[self.flow_id] = sock

    def on_tcp_close(self, sock: socket.socket) -> None:
        """Close the client and forward an EOF marker to the server-side proxy."""
        self._disconnect(sock)

    def _receive(self, sock: socket.socket) -> None:
        """Accept a connection, or read data and send it on as a packet."""

        # With TCP, data on the listening socket means a new client.
        if self.protocol == "tcp" and sock is self.sock:
            self.on_tcp_accept()
            return
        try:
            if self.protocol == "tcp":
                data = sock.recv(self.packet_size)

                # An empty read means that the client closed the connection.
                if not data:
                    self.on_tcp_close(sock)
                    return
                flow_id = self.flow_ids[sock]
            else:
                data, address = sock.recvfrom(self.udp_receive_size)

                # The first datagram from an address starts a new flow.
                if address not in self.flow_ids:
                    self.flow_id += 1
                    self.flow_ids[address] = self.flow_id
                    self.client_addresses[self.flow_id] = address
                flow_id = self.flow_ids[address]
        except OSError:
            self._disconnect(sock)
            return
        self._emit(flow_id, data)

    def send_to_app(self, packet: Packet) -> None:
        """Deliver a TCP payload or one UDP datagram to its originating app."""
        if self.closed:
            return
        if self.protocol == "tcp":
            if packet.flow_id not in self.sockets:
                return

            # The server closed: close the client's connection too.
            if packet.payload is None:
                self._end_flow(packet.flow_id)
            else:
                self._write(packet.flow_id, packet.payload)
        elif packet.flow_id in self.client_addresses:
            self.sock.sendto(packet.payload, self.client_addresses[packet.flow_id])

    def put(self, packet: Packet) -> None:
        """Schedule application delivery after its simulated path delay.

        The simulated network calls this for each reply that arrives.
        """
        self._schedule(packet)

    def close(self) -> None:
        """Also close the listening socket and forget the UDP clients."""
        super().close()
        self.sock.close()
        self.client_addresses.clear()
