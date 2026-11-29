"""A small simulated internet for tests: a local HTTPS server whose routes can misbehave on demand.

Each route is a :class:`Route`, or a callable ``(handler) -> None`` for full control. The server
records every request in ``hits`` so tests can assert what was (and was not) fetched.
"""
from __future__ import annotations

import datetime
import ipaddress
import ssl
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


@dataclass
class Route:
    body: bytes | str = b""
    status: int = 200
    ctype: str = "text/html; charset=utf-8"
    headers: dict = field(default_factory=dict)
    delay: float = 0.0              # seconds to wait before answering (slow server)
    drop_after: int | None = None   # send only this many body bytes, then cut the connection
    repeat: int | None = None       # answer with `status` this many times, then fall back to `then`
    then: Route | None = None
    served: int = 0


def html(*body: str, title: str = "Page", head: str = "") -> str:
    return f"<!doctype html><html><head><title>{title}</title>{head}</head><body>{''.join(body)}</body></html>"


def json_ld(data) -> str:
    import json
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def make_ca(directory: Path):
    """Create a throwaway CA and a localhost/127.0.0.1 server certificate. Returns file paths."""
    def key():
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def name(common):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common)])

    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = key()
    ca = (x509.CertificateBuilder().subject_name(name("Molecule Test CA")).issuer_name(name("Molecule Test CA"))
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    leaf_key = key()
    leaf = (x509.CertificateBuilder().subject_name(name("localhost")).issuer_name(ca.subject)
            .public_key(leaf_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),
                                                        x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                           critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    paths = {"ca": directory / "ca.pem", "cert": directory / "leaf.pem", "key": directory / "leaf-key.pem"}
    paths["ca"].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    paths["cert"].write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    paths["key"].write_bytes(leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))
    return paths


class SimSite:
    def __init__(self, certs: dict, tls: bool = True):
        self.routes: dict[str, Route | object] = {}
        self.hits: list[tuple[str, dict]] = []
        self._lock = threading.Lock()
        site = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                path = self.path
                with site._lock:
                    site.hits.append((path, dict(self.headers)))
                route = site.routes.get(path) or site.routes.get(path.split("?")[0])
                if route is None:
                    return self._send(Route(status=404, body="not found"))
                if callable(route):
                    return route(self)
                with site._lock:
                    route.served += 1
                    current = route
                    if route.repeat is not None and route.served > route.repeat and route.then:
                        current = route.then
                self._send(current)

            def _send(self, route: Route):
                if route.delay:
                    time.sleep(route.delay)
                body = route.body.encode() if isinstance(route.body, str) else route.body
                self.send_response(route.status)
                self.send_header("Content-Type", route.ctype)
                self.send_header("Content-Length", str(len(body)))
                for key, value in route.headers.items():
                    self.send_header(key, value)
                self.end_headers()
                if route.drop_after is not None:
                    self.wfile.write(body[: route.drop_after])
                    self.wfile.flush()
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                self.wfile.write(body)

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass   # dropped connections are the point of some routes

        self.server = Quiet(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certs["cert"], certs["key"])
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.scheme = "https" if tls else "http"
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str = "/") -> str:
        return f"{self.scheme}://localhost:{self.port}{path}"

    def alias(self, path: str = "/") -> str:
        """Same server under a different host name, which counts as a different site."""
        return f"{self.scheme}://127.0.0.1:{self.port}{path}"

    def add(self, path: str, body="", **kwargs) -> Route:
        route = Route(body=body, **kwargs)
        self.routes[path] = route
        return route

    def robots(self, text: str, **kwargs) -> None:
        self.add("/robots.txt", text, ctype="text/plain", **kwargs)

    def paths_hit(self) -> list[str]:
        return [path for path, _ in self.hits]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
