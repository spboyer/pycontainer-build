"""Shared helpers for loopback lockfile index tests."""
import hashlib
import http.server
import threading


class _SimpleIndex:
    """Loopback PEP 503 index that records every request path."""

    def __init__(self, wheels=()):
        self.wheels = {}
        self.requests = []
        for wheel in wheels:
            self.add(wheel)
        index = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                index.requests.append(self.path)
                parts = [part for part in self.path.split("?", 1)[0].split("/") if part]
                body, content_type = None, "text/html"
                if len(parts) == 2 and parts[0] == "simple":
                    links = [
                        f'<a href="/files/{wheel.name}#sha256={hashlib.sha256(wheel.read_bytes()).hexdigest()}">'
                        f"{wheel.name}</a>"
                        for wheel in index.wheels.values()
                        if wheel.name.split("-", 1)[0].replace("_", "-") == parts[1]
                    ]
                    if links:
                        body = ("<html><body>" + "".join(links) + "</body></html>").encode()
                elif len(parts) == 2 and parts[0] == "files":
                    wheel = next((w for w in index.wheels.values() if w.name == parts[1]), None)
                    if wheel:
                        body, content_type = wheel.read_bytes(), "application/octet-stream"
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/simple"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, wheel):
        self.wheels[wheel.name] = wheel

    def close(self):
        self.server.shutdown()
        self.server.server_close()
