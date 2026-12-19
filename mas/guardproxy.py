"""A forward proxy for the browser audit: every connection Chromium makes goes through it, and it connects only to
the public address it checked itself.

A check inside Chromium (a request route) sees the first URL of a redirect chain only, never a WebSocket, and lets
Chromium resolve the name again (DNS rebinding). Here the name is resolved once, each address is checked, and the
socket is opened to that very address: a redirect, a WebSocket or a rebinding name all come back through this check.
"""

from __future__ import annotations

import select
import socket
import socketserver
import threading

from mas.notify import internal_address

MAX_HEADER = 64 * 1024
IDLE_SECONDS = 60


def pick_address(host: str, port: int, allowed_private: str, pinned: dict[str, tuple[str, int]] | None = None
                 ) -> tuple | None:
    """(family, sockaddr) to connect to, or None when the name leads to a private, loopback or link-local address
    (the audited site itself excepted: it may live on a private network). ``pinned`` names (set by the caller
    only, for tests) go where they say."""
    if pinned and host.lower() in pinned:
        ip, pport = pinned[host.lower()]
        return (socket.AF_INET6 if ":" in ip else socket.AF_INET), (ip, pport)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    if not infos:
        return None
    if host.lower() != allowed_private.lower():
        for info in infos:
            if internal_address(info[4][0].split("%", 1)[0]) is not None:
                return None  # one private answer is enough to refuse: the browser could be sent to it
    family, _, _, _, sockaddr = infos[0]
    return family, sockaddr


def _pipe(a: socket.socket, b: socket.socket) -> None:
    socks = [a, b]
    while True:
        ready, _, _ = select.select(socks, [], [], IDLE_SECONDS)
        if not ready:
            return
        for s in ready:
            try:
                data = s.recv(65536)
            except OSError:
                return
            if not data:
                return
            (b if s is a else a).sendall(data)


class _Handler(socketserver.BaseRequestHandler):
    server: "GuardProxy"

    def handle(self) -> None:
        client = self.request
        client.settimeout(30)
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096)
            if not chunk or len(head) > MAX_HEADER:
                return
            head += chunk
        header, _, rest = head.partition(b"\r\n\r\n")
        lines = header.decode("latin-1").split("\r\n")
        try:
            method, target, version = lines[0].split(" ", 2)
        except ValueError:
            return
        if method.upper() == "CONNECT":
            host, _, port = target.rpartition(":")
            body_lines = None
        else:
            if not target.lower().startswith("http://"):
                return self._refuse(client, 400)
            authority, _, path = target[len("http://"):].partition("/")
            host, sep, port = authority.rpartition(":")
            if not sep or not port.isdigit():
                host, port = authority, "80"
            body_lines = [f"{method} /{path} {version}"] + [
                line for line in lines[1:] if not line.lower().startswith(("proxy-", "connection:"))] + ["Connection: close"]
        host = host.strip("[]")
        if not port.isdigit() or not host:
            return self._refuse(client, 400)
        if int(port) not in self.server.site_ports and host.lower() not in self.server.pinned:
            # web ports only, for every host: a page cannot have the browser knock on this server's other services
            # through its public address (:6379, :9200, :8080/admin), which the firewall lets the host itself reach
            self.server.refused.append(f"{host}:{port}")
            return self._refuse(client, 403)
        if host.lower() == self.server.site_host.lower() and host.lower() not in self.server.pinned:
            picked = self.server.site_address(int(port))
        else:
            picked = pick_address(host, int(port), "", self.server.pinned)
        if picked is None:
            self.server.refused.append(host)
            return self._refuse(client, 403)
        family, sockaddr = picked
        try:
            upstream = socket.socket(family, socket.SOCK_STREAM)
            upstream.settimeout(30)
            upstream.connect(sockaddr)
        except OSError:
            return self._refuse(client, 502)
        # the address really reached: the check above was made on it, never on a second lookup
        if host.lower() != self.server.site_host.lower() and host.lower() not in self.server.pinned and \
                internal_address(upstream.getpeername()[0].split("%", 1)[0]) is not None:
            upstream.close()
            return self._refuse(client, 403)
        with upstream:
            if body_lines is None:
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
            else:
                upstream.sendall("\r\n".join(body_lines).encode("latin-1") + b"\r\n\r\n" + rest)
            client.settimeout(None)
            upstream.settimeout(None)
            _pipe(client, upstream)

    @staticmethod
    def _refuse(client: socket.socket, code: int) -> None:
        reason = {400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway"}[code]
        try:
            client.sendall(f"HTTP/1.1 {code} {reason}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
        except OSError:
            pass


class GuardProxy(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, site_host: str, pinned: dict[str, tuple[str, int]] | None = None,
                 site_ports: tuple[int, ...] = (80, 443)) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.site_host = site_host
        self.site_ports = set(site_ports)
        self._site_lock = threading.Lock()
        self._site_addr: tuple | None = None  # (family, ip): resolved once for the whole audit
        self.pinned = {k.lower(): v for k, v in (pinned or {}).items()}
        self.refused: list[str] = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)

    def site_address(self, port: int) -> tuple | None:
        """The audited site may live on a private network, but only on its own web ports, and only at the address
        its name had when the audit began: a page whose name is then pointed at 127.0.0.1 (a TTL of 0) or that
        asks for another port (:7070, :5432) is checked like any other host."""
        with self._site_lock:
            if self._site_addr is None:
                try:
                    infos = socket.getaddrinfo(self.site_host, None, type=socket.SOCK_STREAM)
                except OSError:
                    return None
                if not infos:
                    return None
                self._site_addr = (infos[0][0], infos[0][4][0])
            family, ip = self._site_addr
        if port not in self.site_ports and internal_address(ip.split("%", 1)[0]) is not None:
            return None
        return family, ((ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port))

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def __enter__(self) -> "GuardProxy":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.shutdown()
        self.server_close()


__all__ = ["GuardProxy", "pick_address"]
