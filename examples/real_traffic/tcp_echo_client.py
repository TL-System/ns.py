"""A TCP client that sends one message and prints what the server echoes back.

The times are seconds since the connection was made. Point it at proxy.py to see
the simulated delay, or at tcp_echo_server.py to compare without it:

    uv run python examples/real_traffic/tcp_echo_client.py localhost 5000
"""

import argparse
import socket
import time

if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument("server_host", help="The remote host to connect to.")
    parser.add_argument("server_port", help="The remote port to connect to.", type=int)
    args = parser.parse_args()

    # Connecting to a host
    sock = socket.create_connection((args.server_host, int(args.server_port)))
    init_time = time.time()

    try:
        message = "This is a new message.  It will be echoed."
        print(f'Sent "{message}" at time {(time.time() - init_time):.2f}')
        sock.sendall(bytes(message, "utf-8"))

        # TCP is a stream of bytes: the echo may arrive in several pieces, so read
        # until it is all there.
        amount_received = 0
        amount_expected = len(message)

        while amount_received < amount_expected:
            data = sock.recv(64)
            amount_received += len(data)
            print(f'Received "{data}" at time {(time.time() - init_time):.2f}.')

    finally:
        print("Disconnecting.")
        sock.close()
