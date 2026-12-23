"""One address for the whole cluster (a floating, or virtual, IP) on a local network.

The router's port forwards (80, 443, mail…) point at this address once and for all. The main server carries it next
to its own address; when another server takes over, it takes the address too and tells the network (gratuitous ARP).

It is never written in the system's network settings, on purpose: a server that comes back after a crash must not
carry again an address another one took meanwhile. Mas claims it at start, only when nobody answers on it.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import struct
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from mas.cluster import PRIVATE_NETS, ClusterError

log = logging.getLogger(__name__)

SETTING = "cluster_vip"
PORTS = (80, 443, 22, 7070)
MAS_PORT = 7070  # the private door is on the own address, on purpose
IFACE_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,32}$")


def tcp_alive(address: str, port: int, timeout: float = 2) -> bool:
    """A machine that accepts or refuses the connection is up; one that says nothing may not be."""
    try:
        with socket.create_connection((address, port), timeout=timeout):
            return True
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def any_alive(address: str, ports, connect: Callable[[str, int], bool]) -> bool:
    with ThreadPoolExecutor(max_workers=8) as pool:
        return any(pool.map(lambda p: connect(address, p), ports))


def arp_known(host, address: str) -> bool:
    """The kernel holds a valid hardware address for it (a machine that drops every packet still answers ARP)."""
    for line in (host.read_text("/proc/net/arp") or "").splitlines()[1:]:
        cells = line.split()
        if len(cells) >= 4 and cells[0] == address:
            try:
                return bool(int(cells[2], 16) & 0x2) and cells[3] != "00:00:00:00:00:00"
            except ValueError:
                return False
    return False


class VirtualIp:
    ARP_WAIT = 12.0  # seconds for the kernel to forget the hardware address of a machine that is gone

    def __init__(self, cluster, connect: Callable[[str, int], bool] = tcp_alive,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.cluster, self.connect, self.sleep = cluster, connect, sleep

    def address(self) -> str | None:
        return self.cluster.db.get_setting(SETTING) or None

    def _interfaces(self) -> list[dict]:
        from mas.lan import interfaces
        return interfaces(self.cluster.host)

    def _held(self, address: str) -> bool:
        """Is it on this server? Raises when that cannot be read: "not held" would let two servers carry it."""
        res = self.cluster.host.run(["ip", "-o", "-4", "addr", "show"], timeout=10)
        if res is None or not res.ok:
            raise ClusterError("the addresses of this server could not be read (ip addr)")
        return any(cells[3].split("/")[0] == address for cells in map(str.split, res.stdout.splitlines())
                   if len(cells) > 3 and cells[2] == "inet")

    def _interface(self, address: str) -> str | None:
        ip = ipaddress.ip_address(address)
        for i in self._interfaces():
            if i["network"].prefixlen < 31 and ip in i["network"]:
                return i["name"].split("@")[0]
        return None

    def validate(self, address: str) -> str:
        try:
            ip = ipaddress.IPv4Address(address.strip())
        except ValueError:
            raise ClusterError(f"{address!r} is not an IPv4 address") from None
        if not any(ip in net for net in PRIVATE_NETS):
            raise ClusterError(f"{ip} is not a private address: choose a free address of your local network")
        current = self.address()
        if any(i["address"] == str(ip) for i in self._interfaces()) and str(ip) != current:
            raise ClusterError(f"{ip} is already this server's own address: choose a free one")
        nets = [i["network"] for i in self._interfaces() if i["network"].prefixlen < 31 and ip in i["network"]]
        if not nets:
            raise ClusterError(f"{ip} is not in the local network of this server")
        if ip in (nets[0].network_address, nets[0].broadcast_address):
            raise ClusterError(f"{ip} is reserved in this network: choose another one")
        if str(ip) == self.cluster.address() or any(s.get("address") == str(ip)
                                                    for s in self.cluster.db.list_cluster_servers()):
            raise ClusterError(f"{ip} is the own address of a server of the cluster: choose a free one")
        return str(ip)

    def answers(self, address: str) -> bool:
        """Does another machine carry it? In doubt, yes."""
        if any_alive(address, PORTS, self.connect):
            return True
        waited = 0.0
        while arp_known(self.cluster.host, address):
            if waited >= self.ARP_WAIT:
                return True
            self.sleep(2)
            waited += 2
            if self.connect(address, PORTS[0]):  # also makes the kernel ask for the hardware address again
                return True
        return False

    def set(self, address: str | None) -> dict | None:
        current = self.address()
        if not address or not address.strip():
            if current:
                self.release()
            self.cluster.db.set_setting(SETTING, None)
            return None
        wanted = self.validate(address)
        if not self._held(wanted) and self.answers(wanted):
            raise ClusterError(f"{wanted} is already used by another device: choose a free address, outside the range "
                               "your router gives out (DHCP)")
        if current and current != wanted:
            self.release()
        self.cluster.db.set_setting(SETTING, wanted)
        try:
            self.claim(check=False)
        except ClusterError:
            self.cluster.db.set_setting(SETTING, None)
            raise
        return self.status()

    def status(self) -> dict | None:
        address = self.address()
        if not address:
            return None
        try:
            held = self._held(address)
        except ClusterError:
            held = False
        return {"address": address, "interface": self._interface(address), "held": held}

    def own_ports(self) -> list[int]:
        """Ports open on this server's own address only: they do not answer on a floating address."""
        own = {i["address"] for i in self._interfaces()} - {self.address()}
        res = self.cluster.host.run(["ss", "-H", "-ltn"], timeout=10)
        found = set()
        for line in (res.stdout if res and res.ok else "").splitlines():
            cells = line.split()
            address, _, port = (cells[3] if len(cells) > 3 else "").rpartition(":")
            if address.split("%")[0] in own and port.isdigit():
                found.add(int(port))
        return sorted(found - {MAS_PORT})

    def network(self) -> dict | None:
        """The local network of this server: its address and the range a floating address is chosen in."""
        for i in self._interfaces():
            if i["network"].prefixlen < 31 and i["address"] != self.address():
                return {"interface": i["name"].split("@")[0], "address": i["address"], "network": str(i["network"])}
        return None

    def suggest(self) -> str | None:
        """An address nobody answers on, near the end of the network: routers usually give out the first ones."""
        here = self.network()
        if here is None:
            return None
        last = int(ipaddress.ip_network(here["network"]).broadcast_address)
        for back in range(5, 11):  # .250 to .245 of a /24: the last ones are often the router's
            address = str(ipaddress.IPv4Address(last - back))
            try:
                if not self.answers(self.validate(address)):
                    return address
            except ClusterError:
                continue
        return None

    def claim(self, check: bool = True) -> bool:
        """Carry the address, and tell the network. True when it was not carried before."""
        address = self.address()
        if not address or self._held(address):
            return False
        interface = self._interface(address)
        if interface is None:
            raise ClusterError(f"no interface of this server is in the network of {address}")
        if check and self.answers(address):
            raise ClusterError(f"{address} still answers from another machine: not taken")
        res = self.cluster.host.run(["ip", "addr", "add", f"{address}/32", "dev", interface], timeout=10)
        if res is None or (not res.ok and "File exists" not in res.stderr):
            raise ClusterError(f"{address} could not be added to {interface}: "
                               f"{(res.stderr.strip()[-200:] if res else 'ip not found')}")
        # mas.service may not open the raw socket ARP needs: sent from a unit of its own
        said = self.cluster.host.run(["systemd-run", "--quiet", "--wait", "--pipe", "--collect", sys.executable,
                                      "-m", "mas.vip", interface, address], timeout=30)
        if said is None or not said.ok:
            log.warning("the network was not told that %s moved here: it may take a few minutes to notice", address)
        self.cluster.db.audit("cluster", "vip-claim", True, detail=f"{address} on {interface}")
        return True

    def release(self) -> bool:
        address = self.address()
        if not address or not self._held(address):
            return False
        interface = next((i["name"].split("@")[0] for i in self._interfaces() if i["address"] == address),
                         None) or self._interface(address)
        res = self.cluster.host.run(["ip", "addr", "del", f"{address}/32", "dev", interface or ""], timeout=10)
        if res is None or not res.ok:
            raise ClusterError(f"{address} could not be removed from {interface}")
        self.cluster.db.audit("cluster", "vip-release", True, detail=f"{address} on {interface}")
        return True

    def tick(self) -> None:
        if not self.address():
            return
        try:
            if self.cluster.superseded() or self.cluster.driven_by():
                self.release()
            else:
                self.claim()
        except ClusterError as exc:
            log.warning("floating address: %s", exc)


def announcement(mac: bytes, address: str) -> bytes:
    """A gratuitous ARP frame: "``address`` is at ``mac``", to everyone."""
    ip = socket.inet_aton(address)
    return (b"\xff" * 6 + mac + struct.pack("!H", 0x0806)
            + struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1) + mac + ip + b"\x00" * 6 + ip)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not IFACE_RE.fullmatch(argv[0]):
        print("usage: python -m mas.vip <interface> <address>", file=sys.stderr)
        return 2
    ipaddress.IPv4Address(argv[1])
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW) as sock:
        sock.bind((argv[0], 0))
        frame = announcement(sock.getsockname()[4][:6], argv[1])
        for i in range(4):
            if i:
                time.sleep(0.5)
            sock.send(frame)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
