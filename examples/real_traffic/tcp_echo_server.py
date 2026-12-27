"""A simple TCP echo server.

It listens on localhost, prints what it receives and sends the same bytes back,
one connection at a time, with times in seconds since it started. Use it as the
server behind proxy.py:

    uv run python examples/real_traffic/tcp_echo_server.py 10000
"""

import argparse
import socket
import time

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("listen_port", help="The port this process will listen on.", type=int)

    args = parser.parse_args()

    # Create a TCP/IP socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    # Bind the socket to the port
    server_address = ("localhost", int(args.listen_port))
    print("starting up on {} port {}".format(*server_address))
    sock.bind(server_address)

    # Listen for incoming connections
    sock.listen(1)
    init_time = time.time()

    while True:
        # Wait for a connection
        print("waiting for a connection")
        connection, client_address = sock.accept()

        try:
            print("connection from", client_address)

            # Receive the data in small chunks and retransmit it. An empty chunk
            # means that the client has closed the connection.
            while True:
                data = connection.recv(64)
                print(f'received "{data}" at time {(time.time() - init_time):.2f}.')
                if data:
                    print(
                        f'sending "{data}" back to the client at time {time.time() - init_time:.2f}'
                    )
                    connection.sendall(data)
                else:
                    print(
                        f"no more data from {client_address} at time "
                        f"{(time.time() - init_time):.2f}"
                    )
                    break

        finally:
            # Clean up the connection
            connection.close()
