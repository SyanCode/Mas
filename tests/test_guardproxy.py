"""The browser audit's proxy: the audited site is reachable on its own web ports only, at the address it had first."""

import socket

from mas import guardproxy
from mas.guardproxy import GuardProxy


def connect_through(proxy: GuardProxy, target: str) -> bytes:
    with socket.create_connection(proxy.server_address, timeout=5) as c:
        c.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        return c.recv(100)


def test_the_site_is_open_on_its_own_port_only():
    site = socket.socket()
    site.bind(("127.0.0.1", 0))
    site.listen(5)
    other = socket.socket()
    other.bind(("127.0.0.1", 0))  # a local service on another port (Mas on 7070, a database...)
    other.listen(5)
    sport, oport = site.getsockname()[1], other.getsockname()[1]
    with GuardProxy("127.0.0.1", site_ports=(80, 443, sport)) as proxy:
        assert connect_through(proxy, f"127.0.0.1:{sport}").startswith(b"HTTP/1.1 200")
        assert connect_through(proxy, f"127.0.0.1:{oport}").startswith(b"HTTP/1.1 403")
        assert connect_through(proxy, f"localhost:{sport}").startswith(b"HTTP/1.1 403")  # another name: checked
    site.close()
    other.close()


def test_the_site_name_is_resolved_once(monkeypatch):
    answers = [[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
               [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]]  # then rebound to this server
    proxy = GuardProxy("shop.example.com")
    monkeypatch.setattr(guardproxy.socket, "getaddrinfo", lambda *a, **k: answers.pop(0) if answers else [])
    try:
        assert proxy.site_address(443)[1] == ("93.184.216.34", 443)
        assert proxy.site_address(7070)[1] == ("93.184.216.34", 7070)  # still the first, public address
    finally:
        proxy.server_close()


def test_other_hosts_are_reached_on_web_ports_only():
    """Through this server's public name, :6379 or :9200 would be its own services, which the firewall lets it reach."""
    with GuardProxy("shop.example.com") as proxy:
        assert connect_through(proxy, "example.net:6379").startswith(b"HTTP/1.1 403")
        assert "example.net:6379" in proxy.refused
