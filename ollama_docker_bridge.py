import socket
import socketserver
import select
import sys

HOST = sys.argv[1]
PORT = 11435

class Proxy(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            upstream = socket.create_connection(("127.0.0.1", 11434), timeout=10)
            with upstream:
                sockets = [self.request, upstream]
                while True:
                    ready, _, _ = select.select(sockets, [], [])
                    for src in ready:
                        data = src.recv(65536)
                        if not data:
                            return
                        dst = upstream if src is self.request else self.request
                        dst.sendall(data)
        except (OSError, ConnectionError):
            pass

class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

with Server((HOST, PORT), Proxy) as server:
    print(f"Ollama bridge: {HOST}:{PORT} -> 127.0.0.1:11434", flush=True)
    server.serve_forever()
