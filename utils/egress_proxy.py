"""Domain-allowlisting HTTP(S) proxy for sandboxed agent commands.

Seatbelt can filter network access by IP and port, not by domain. So in
``SANDBOX_NETWORK=allowlist`` mode the sandbox only lets commands reach
localhost, and their ``HTTP(S)_PROXY`` points here. This proxy then decides
per request:

- ``CONNECT host:port`` (HTTPS, git over https, go/pip/npm downloads): the host
  must match the allowlist and the port must be 443 or 80. The TLS stream is
  tunnelled untouched; nothing is decrypted.
- Plain ``GET http://host/...``: same host check, then forwarded.

Anything else gets ``403`` with a message naming the blocked host, so the agent
sees why its command failed. Blocked hosts are logged.

The proxy binds to 127.0.0.1 on an ephemeral port and runs in daemon threads
inside the orchestrator process.
"""
from __future__ import annotations

import logging
import select
import socket
import socketserver
import threading
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_ALLOWED_PORTS = frozenset({80, 443})
_IDLE_TIMEOUT = 120  # seconds without traffic before a tunnel is closed


def host_allowed(host: str, allowlist) -> bool:
    """True if *host* equals an allowlisted domain or is a subdomain of one."""
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return False
    for domain in allowlist:
        domain = domain.strip().lower().lstrip(".")
        if host == domain or host.endswith("." + domain):
            return True
    return False


def _split_host_port(authority: str, default_port: int) -> tuple[str, int]:
    authority = authority.strip()
    if authority.startswith("["):  # [ipv6]:port
        host, _, rest = authority[1:].partition("]")
        port = rest.lstrip(":")
    else:
        host, _, port = authority.partition(":")
    try:
        return host, int(port) if port else default_port
    except ValueError:
        return host, -1


def _pipe(a: socket.socket, b: socket.socket) -> None:
    sockets = [a, b]
    try:
        while True:
            readable, _, errored = select.select(sockets, [], sockets, _IDLE_TIMEOUT)
            if errored or not readable:
                return
            for s in readable:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        return


class _Handler(socketserver.StreamRequestHandler):
    server: "_ProxyServer"
    # Unbuffered: the header lines are read byte-wise so nothing that follows
    # them (a request body, an eager TLS ClientHello) is stranded in a Python
    # buffer that the raw-socket pipe below would never forward.
    rbufsize = 0

    def _deny(self, host: str, why: str) -> None:
        logger.warning("sandbox egress blocked: %s (%s)", host, why)
        self.server.blocked.append(host)
        body = (
            f"Blocked by the agent sandbox network allowlist: {host} ({why}). "
            f"Only package registries and source hosts in SANDBOX_ALLOWED_DOMAINS "
            f"are reachable.\n"
        ).encode()
        try:
            self.wfile.write(
                b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\n"
                b"Connection: close\r\nContent-Length: "
                + str(len(body)).encode() + b"\r\n\r\n" + body
            )
        except OSError:
            pass

    def handle(self) -> None:
        try:
            request_line = self.rfile.readline(65537).decode("latin-1")
        except OSError:
            return
        parts = request_line.split()
        if len(parts) != 3:
            return
        method, target, version = parts
        headers = []
        while True:
            line = self.rfile.readline(65537)
            if not line or line in (b"\r\n", b"\n"):
                break
            headers.append(line)

        if method.upper() == "CONNECT":
            host, port = _split_host_port(target, 443)
            if port not in _ALLOWED_PORTS:
                return self._deny(f"{host}:{port}", "port not allowed")
            if not host_allowed(host, self.server.allowlist):
                return self._deny(host, "domain not in allowlist")
            try:
                upstream = socket.create_connection((host, port), timeout=15)
            except OSError as e:
                self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                logger.info("sandbox egress connect failed: %s:%s (%s)", host, port, e)
                return
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self.wfile.flush()
            with upstream:
                _pipe(self.connection, upstream)
            return

        url = urlsplit(target)
        if url.scheme != "http" or not url.hostname:
            return self._deny(target[:100], "only absolute http:// URLs or CONNECT")
        port = url.port or 80
        if port not in _ALLOWED_PORTS:
            return self._deny(f"{url.hostname}:{port}", "port not allowed")
        if not host_allowed(url.hostname, self.server.allowlist):
            return self._deny(url.hostname, "domain not in allowlist")
        path = url.path or "/"
        if url.query:
            path += "?" + url.query
        try:
            upstream = socket.create_connection((url.hostname, port), timeout=15)
        except OSError:
            self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return
        with upstream:
            kept = [h for h in headers
                    if not h.lower().startswith((b"proxy-", b"connection:"))]
            upstream.sendall(
                f"{method} {path} {version}\r\n".encode("latin-1")
                + b"".join(kept) + b"Connection: close\r\n\r\n"
            )
            _pipe(self.connection, upstream)


class _ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, allowlist):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.allowlist = list(allowlist)
        self.blocked: list[str] = []


_lock = threading.Lock()
_server: _ProxyServer | None = None


def start(allowlist) -> int:
    """Start the shared proxy once; return its port."""
    global _server
    with _lock:
        if _server is None:
            _server = _ProxyServer(allowlist)
            threading.Thread(
                target=_server.serve_forever, name="sandbox-egress-proxy", daemon=True,
            ).start()
            logger.info(
                "Sandbox egress proxy on 127.0.0.1:%d (%d allowed domains)",
                _server.server_address[1], len(_server.allowlist),
            )
        return _server.server_address[1]


def stop() -> None:
    global _server
    with _lock:
        if _server is not None:
            _server.shutdown()
            _server.server_close()
            _server = None
