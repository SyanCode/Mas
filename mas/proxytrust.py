"""Who may tell Mas the visitor's address (``X-Real-IP``).

Mas listens on 127.0.0.1 behind nginx (or Caddy / Apache with ``mas front``), so the address of every request is the
loopback one and the visitor's comes in ``X-Real-IP``. Any process of the server can reach 127.0.0.1:7070 too,
including the apps, which run as their own users: trusting the header from every local connection let such a process
spread its login or token attempts over made-up addresses and escape the per-address limits.

The header is now believed only when the local connection belongs to root or to the user of a web server (www-data,
nginx, http, caddy, apache, wwwrun…). The owner is read from ``/proc/net/tcp`` / ``tcp6``: the client end of the
connection is the line whose local address is the peer's, and its ``uid`` column says whose socket it is. When that
cannot be read (not Linux, a test client) the old rule applies: loopback is trusted.
"""

from __future__ import annotations

import ipaddress
import threading
import time

from mas.collectors.processes import load_users

LOOPBACK = {"127.0.0.1", "::1"}
WEB_USERS = ("root", "www-data", "nginx", "http", "caddy", "apache", "wwwrun", "haproxy", "traefik", "_www")
_CACHE_SECONDS = 2.0


def _hex_endpoint(ip: str, port: int) -> set[str]:
    """How (ip, port) is written in /proc/net/tcp and tcp6 (little-endian words, upper-case hex)."""
    addr = ipaddress.ip_address(ip)
    forms = set()
    candidates = [addr]
    if addr.version == 4:
        candidates.append(ipaddress.IPv6Address(f"::ffff:{ip}"))
    elif addr.ipv4_mapped:
        candidates.append(addr.ipv4_mapped)
    for a in candidates:
        raw = a.packed
        words = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
        forms.add(f"{words.hex().upper()}:{port:04X}")
    return forms


def socket_uid(host, peer_ip: str, peer_port: int, server: tuple[str, int] | None = None) -> int | None:
    """uid owning the local TCP socket (peer_ip, peer_port) connected to Mas, or None when it cannot be told.

    Only a live connection counts (state 01, ESTABLISHED, with an inode), and with ``server`` only one whose other
    end is Mas's own listening address. The kernel lists every TIME_WAIT socket as root's (uid 0, inode 0), and a
    local user may bind the same port again over one: taking the first line that matches let them pass for root."""
    try:
        wanted = _hex_endpoint(peer_ip, peer_port)
        remote = _hex_endpoint(server[0], server[1]) if server and server[0] and server[1] else None
    except ValueError:
        return None
    found = set()
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        text = host.read_text(path) or ""
        for line in text.splitlines()[1:]:
            cols = line.split()
            if (len(cols) > 9 and cols[1].upper() in wanted and cols[3] == "01" and cols[9] != "0"
                    and cols[7].isdigit() and (remote is None or cols[2].upper() in remote)):
                found.add(int(cols[7]))
    return found.pop() if len(found) == 1 else None  # two owners: cannot tell, so not trusted


class ProxyTrust:
    def __init__(self, host) -> None:
        self.host = host
        self._lock = threading.Lock()
        self._web_uids: tuple[float, set[int]] = (0.0, set())
        self._seen: dict[tuple[str, int], tuple[float, bool]] = {}

    def web_uids(self) -> set[int]:
        now = time.monotonic()
        at, uids = self._web_uids
        if now - at > 300:
            users = load_users(self.host)
            uids = {0} | {u.uid for u in users.values() if u.name in WEB_USERS}
            self._web_uids = (now, uids)
        return uids

    def trusted(self, peer_ip: str | None, peer_port: int | None, server: tuple[str, int] | None = None) -> bool:
        """May this connection set X-Real-IP?"""
        if peer_ip not in LOOPBACK:
            return False
        if not peer_port or not self.host.exists("/proc/net/tcp"):
            return True  # cannot tell (not Linux): the loopback rule of before
        key, now = (peer_ip, peer_port), time.monotonic()
        with self._lock:
            hit = self._seen.get(key)
            if hit and now - hit[0] < _CACHE_SECONDS:
                return hit[1]
        uid = socket_uid(self.host, peer_ip, peer_port, server)
        # A connection already gone (the client reset it right after sending) proves nothing: its header is not
        # trusted, or a local user could send X-Real-IP and vanish before the lookup.
        ok = uid is not None and uid in self.web_uids()
        if not ok:  # only refusals are remembered: a local user could reuse the port of nginx's closed connection
            with self._lock:
                if len(self._seen) > 4096:
                    self._seen.clear()
                self._seen[key] = (now, ok)
        return ok

    def client_ip(self, peer_ip: str | None, peer_port: int | None, real_ip: str | None,
                  server: tuple[str, int] | None = None) -> str:
        """``server``: Mas's own (address, port) of this connection (the ASGI scope's), so that only the socket
        connected to it counts."""
        if real_ip and self.trusted(peer_ip, peer_port, server):
            return real_ip
        return peer_ip or "unknown"
