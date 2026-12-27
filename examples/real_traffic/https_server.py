"""A simple HTTPS server.

It serves the files of the current directory on localhost, to show that an
encrypted connection also passes through proxy.py, which only relays bytes.
`cert_file` is one PEM file holding both the certificate and its private key:

    openssl req -new -x509 -keyout server_cert.pem -out server_cert.pem -days 365 -nodes
    uv run python examples/real_traffic/https_server.py 4443 server_cert.pem
    uv run python examples/real_traffic/proxy.py 5000 localhost 4443 tcp
    curl -v https://localhost:5000 --insecure
"""

import argparse
import ssl
from http.server import HTTPServer, SimpleHTTPRequestHandler

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("listen_port", help="The port this process will listen on.", type=int)
    parser.add_argument("cert_file", help="The server certificate file.", type=str)

    args = parser.parse_args()

    httpd = HTTPServer(("localhost", int(args.listen_port)), SimpleHTTPRequestHandler)

    # Wrap the listening socket, so that every connection is encrypted with TLS.
    ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)

    # If set to True, only the hostname that matches the certificate will be accepted
    ssl_context.check_hostname = False
    ssl_context.load_cert_chain(certfile=args.cert_file)
    with ssl_context.wrap_socket(httpd.socket, server_side=True) as ssock:
        httpd.socket = ssock
        httpd.serve_forever()
