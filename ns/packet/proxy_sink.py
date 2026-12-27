"""Forward simulated payloads to a real server and return its socket responses.

This is the far end of the bridge that `proxy_generator.py` starts. Packets
arrive here from the simulated network. Their bytes go to a real server over a
real socket, once enough wall (real) time has passed to match the simulated
delay. The server's replies become packets that go back through `out`.
"""

import socket
import warnings

import simpy

from ns.packet.packet import Packet
from ns.packet.proxy_generator import _ProxyIO
from ns.packet.sink import PacketSink


class ProxySink(_ProxyIO, PacketSink):
    """A server-side proxy with PacketSink's arrival statistics.

    Each flow owns one TCP connection or connected UDP socket, so responses
    retain their originating flow ID. Connect/send use a one-second timeout.
    ``close()`` releases all flows and cancels delayed sends. See docs/proxies.md
    for wall-clock timing, UDP receive limits, and TCP EOF constraints.

    Parameters
    ----------
    env: simpy.Environment
        the simulation environment, a plain one (not a RealtimeEnvironment).
    element_id: str
        the ID of this element, written into each reply packet as `src`.
    destination: tuple of str and int
        host name and port number of the real server.
    packet_size: int
        the most bytes of one TCP receive. Defaults to 40960.
    protocol: str
        "tcp" or "udp". Defaults to "tcp".
    rec_arrivals, absolute_arrivals, rec_waits, rec_flow_ids: bool
        what to record, as in `PacketSink`. All default to False, so that only
        the counters are kept, keyed by `packet.src` rather than by flow.
    debug: bool
        whether to print each packet. Defaults to False.
    """

    def __init__(
        self,
        env: simpy.Environment,
        element_id: str,
        destination: tuple[str, int],
        packet_size: int = 40960,
        protocol: str = "tcp",
        rec_arrivals: bool = False,
        absolute_arrivals: bool = False,
        rec_waits: bool = False,
        rec_flow_ids: bool = False,
        debug: bool = False,
    ) -> None:
        PacketSink.__init__(
            self, env, rec_arrivals, absolute_arrivals, rec_waits, rec_flow_ids, debug
        )
        self._init_io(env, element_id, packet_size, protocol, debug)

        # The real server, and the number of reply packets created.
        self.destination = destination
        self._packet_id = 0
        self.action = env.process(self.run())

    @property
    def responses_sent(self) -> int:
        """Reply packets created so far, TCP end-of-stream markers included."""
        return self._packet_id

    def _inputs(self) -> list[socket.socket]:
        return list(self.sockets.values())

    def on_tcp_accept(self, packet: Packet) -> None:
        """Open a bounded server connection (also used for connected UDP).

        Called for the first packet of a flow. A failure to connect is raised.
        """
        if self.protocol == "tcp":
            # This tries every address of the name. A server may listen on the IPv6
            # address of "localhost" only.
            sock = socket.create_connection(self.destination, self.socket_timeout)
        else:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.settimeout(self.socket_timeout)
                sock.connect(self.destination)
            except OSError:
                sock.close()
                raise
        self.flow_ids[sock] = packet.flow_id
        self.sockets[packet.flow_id] = sock

    def on_tcp_close(self, sock: socket.socket) -> None:
        """Close a server flow and return its TCP EOF marker to the client."""
        self._disconnect(sock)

    def _receive(self, sock: socket.socket) -> None:
        """Read a reply from the server and send it back as a packet."""
        try:
            limit = self.packet_size if self.protocol == "tcp" else self.udp_receive_size
            data = sock.recv(limit)
        except OSError:
            self._disconnect(sock)
            return

        # With TCP, an empty read means that the server closed the connection.
        if self.protocol == "tcp" and not data:
            self.on_tcp_close(sock)
        else:
            self._emit(self.flow_ids[sock], data)

    def send_to_app(self, packet: Packet) -> None:
        """Send all TCP bytes, or one UDP datagram, when its deadline is due."""
        if self.closed or packet.flow_id in self._retired_flows:
            return

        # The client closed: close the server connection too.
        if self.protocol == "tcp" and packet.payload is None:
            self._close_flow(packet.flow_id)
            return

        # Each flow connects to the server on its first packet.
        if packet.flow_id not in self.sockets:
            try:
                self.on_tcp_accept(packet)
            except OSError as error:
                # Only this client is affected: close its connection, as the server
                # would have, and keep the simulation running for the others.
                warnings.warn(f"{self.element_id} cannot reach {self.destination}: {error}")
                if self.protocol == "tcp":
                    self._close_flow(packet.flow_id)
                    self._emit(packet.flow_id, None)
                return
        sock = self.sockets[packet.flow_id]
        try:
            if self.protocol == "tcp":
                sock.sendall(packet.payload)
            else:
                sock.send(packet.payload)
        except OSError:
            # A sendall timeout may follow a partial write: terminate the flow,
            # rather than silently claiming success or replaying duplicate bytes.
            self._disconnect(sock)

    def put(self, packet: Packet) -> simpy.Event | None:
        """Record data arrival once and schedule real delivery in wall seconds.

        The simulated network calls this for each packet that arrives. Returns
        None, which means dropped, once the proxy is closed.
        """
        if self.closed:
            return None

        # Statistics describe arrival here, before the real delivery.
        if packet.payload is not None:  # EOF is control traffic, not application data.
            PacketSink.put(self, packet)
        self._schedule(packet)

        return self._accepted
