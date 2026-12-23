"""Mas servers of the same private network finding each other, before any join token exists.

Two small doors, on private addresses only (``[cluster] discoverable = false`` closes them):

- UDP 7071: a server that asks "who runs Mas here?" gets a short answer: a name, a port, whether the server is
  already driven by another one. No version, no secret. The question is always longer than the answer (nothing to
  amplify), and only private addresses are answered. What it says is a hint, never trusted: joining needs the
  pairing of ``mas.pairing``, confirmed by a person on the other server;
- TCP 7070 on the private address: only the calls between servers (signed, ``mas.clusterseal``) and the pairing.
  The dashboard and the rest of the API stay on 127.0.0.1 behind nginx.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable

from mas.cluster import PRIVATE_NETS, Cluster

log = logging.getLogger(__name__)

UDP_PORT = 7071
QUESTION_SIZE = 512   # padded: an answer is never larger
INSTANCE_SETTING = "cluster_instance"  # random id of this Mas: a server with two addresses is one server
# Bridges and tunnels of containers and virtual machines: not the network between the servers.
VIRTUAL_RE = re.compile(r"^(lo|docker|br-|veth|virbr|vnet|lxc|lxd|incus|cni|flannel|cali|cilium|podman|tap|kube)")
LINE_RE = re.compile(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)(?:/(\d+))?\s")
MAX_SWEEP = 1024      # addresses asked one by one at most
LAN_FLAG = "mas.lan"  # scope key: the request came through the private door
PEER_PATHS = re.compile(r"^/api/cluster/(self|state|fix|takeover|tokens/rotate|copies/[^/]+(/releases/\d+)?)$")
PAIR_PATHS = re.compile(r"^/api/cluster/pair(/[0-9a-f]{32})?$")


def is_private(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in net for net in PRIVATE_NETS)


def interfaces(host) -> list[dict]:
    """[{name, address, network}] of the private IPv4 addresses of this server, containers' bridges left out."""
    res = host.run(["ip", "-o", "-4", "addr", "show"], timeout=10)
    out = []
    for line in (res.stdout if res and res.ok else "").splitlines():
        m = LINE_RE.match(line)
        if not m or VIRTUAL_RE.match(m[1]) or not is_private(m[2]):
            continue
        out.append({"name": m[1], "address": m[2], "network": ipaddress.ip_network(f"{m[2]}/{m[3] or 32}", strict=False)})
    return out


def instance_id(db) -> str:
    found = db.get_setting(INSTANCE_SETTING)
    if not found:
        found = secrets.token_hex(8)
        db.set_setting(INSTANCE_SETTING, found)
    return found


# -- the private HTTP door -------------------------------------------------------------------------------------


class LanDoor:
    """In front of the application on the private address: the calls between servers and the pairing, nothing else.
    Cookies are dropped: no session of the dashboard is ever valid here."""

    def __init__(self, app, whole: bool = False) -> None:
        self.app = app
        self.whole = whole  # an agent: its few routes are all private ones, the door only says who came this way

    async def __call__(self, scope, receive, send):
        if self.whole:
            near = scope["type"] == "http" and is_private((scope.get("client") or ("", 0))[0])
            return await self.app({**scope, LAN_FLAG: True} if near else scope, receive, send)
        if scope["type"] != "http":
            return
        path = scope["path"]
        signed = any(k == b"authorization" and v.startswith(b"MasSeal ") for k, v in scope["headers"])
        client = (scope.get("client") or ("", 0))[0]
        if not is_private(client) or not (PAIR_PATHS.match(path) or (signed and PEER_PATHS.match(path))):
            body = b'{"detail":"not found"}'
            await send({"type": "http.response.start", "status": 404, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        headers = [(k, v) for k, v in scope["headers"] if k not in (b"cookie", b"x-real-ip", b"x-forwarded-for")]
        await self.app({**scope, "headers": headers, LAN_FLAG: True}, receive, send)


def door_addresses(cluster: Cluster) -> list[str]:
    """Where the private door listens: the private addresses of this server, while it can be found or is driven."""
    if not (cluster.config.cluster_discoverable or cluster.db.list_cluster_tokens()):
        return []
    found = [i["address"] for i in interfaces(cluster.host)]
    chosen = cluster.address()
    if chosen and ":" not in chosen and chosen not in found:
        found.append(chosen)
    return found[:8]


async def serve_door(app, cluster: Cluster, port: int, every: float = 60) -> None:
    """Keep the private door open on the addresses of the moment (a VPN comes up after Mas, a lease changes)."""
    import uvicorn

    from mas.bodylimit import AGENT_LIMIT, BodyLimit

    class Quiet(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):  # the main server handles SIGTERM
            yield

    door = BodyLimit(LanDoor(app), limit=AGENT_LIMIT)
    running: dict[str, tuple] = {}
    try:
        while True:
            try:
                wanted = set(await asyncio.to_thread(door_addresses, cluster))
            except Exception:  # noqa: BLE001 - looked at again in a minute
                log.exception("private addresses not read")
                wanted = set(running)
            for address in [a for a in running if a not in wanted or running[a][1].done()]:
                running.pop(address)[0].should_exit = True
            for address in sorted(wanted - set(running)):
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:  # bound here: uvicorn ends the whole process when it cannot bind
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.bind((address, port))
                except OSError as exc:
                    sock.close()
                    log.info("private door not open on %s:%s (%s)", address, port, exc)
                    continue
                server = Quiet(uvicorn.Config(door, lifespan="off", access_log=False, proxy_headers=False,
                                              server_header=False, log_level="warning", limit_concurrency=64))
                running[address] = (server, asyncio.create_task(server.serve(sockets=[sock])))
            await asyncio.sleep(every)
    finally:
        for server, _ in running.values():
            server.should_exit = True


# -- the question and its answer -------------------------------------------------------------------------------


def question(nonce: str) -> bytes:
    raw = json.dumps({"mas": 1, "who": nonce}).encode()
    return raw + b" " * (QUESTION_SIZE - len(raw))


def answer(cluster: Cluster, data: bytes) -> bytes | None:
    """The answer to a question, or None (not one, or an answer that would be larger than it)."""
    if len(data) < QUESTION_SIZE:
        return None
    try:
        asked = json.loads(data)
    except (ValueError, RecursionError):
        return None
    nonce = asked.get("who") if isinstance(asked, dict) and asked.get("mas") == 1 else None
    if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{16}", nonce):
        return None
    # ``heard``: seconds since the main server last called, asked by a standby before it takes over
    raw = json.dumps({"mas": 1, "n": nonce, "id": instance_id(cluster.db), "name": cluster.name()[:60],
                      "port": cluster.config.port, "driven": cluster.driven_by() is not None,
                      "former": cluster.superseded() is not None, "found": cluster.config.cluster_discoverable,
                      "heard": cluster.heard_ago()}).encode()
    return raw if len(raw) <= len(data) else None


class Beacon:
    """Answers the questions of the other servers (a thread, asleep the rest of the time)."""

    def __init__(self, cluster: Cluster, port: int = UDP_PORT, bind: str = "") -> None:
        self.cluster, self.port, self.bind = cluster, port, bind
        self.sock: socket.socket | None = None
        self._minute, self._count = 0, 0

    def start(self) -> bool:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((self.bind, self.port))
        except OSError as exc:
            sock.close()
            log.warning("this server cannot be found by the others: UDP %s is taken (%s)", self.port, exc)
            return False
        self.sock = sock
        threading.Thread(target=self._run, daemon=True, name="mas-beacon").start()
        return True

    def _run(self) -> None:
        while self.sock is not None:
            try:
                data, sender = self.sock.recvfrom(2048)
                minute = int(time.monotonic() // 60)
                if minute != self._minute:
                    self._minute, self._count = minute, 0
                self._count += 1
                if self._count > 600 or not (is_private(sender[0]) or self.bind.startswith("127.")):
                    continue
                reply = answer(self.cluster, data)
                if reply:
                    self.sock.sendto(reply, sender)
            except OSError:
                if self.sock is None or self.sock.fileno() < 0:
                    return
                time.sleep(0.2)
            except Exception:  # noqa: BLE001 - a bad datagram must not end the thread
                log.exception("discovery answer failed")

    def stop(self) -> None:
        sock, self.sock = self.sock, None
        if sock is not None:
            sock.close()


def ask(targets: list[str], timeout: float = 2.0, port: int = UDP_PORT) -> list[dict]:
    """Ask each address (a broadcast one too); what answers, with the address it answered from."""
    nonce = secrets.token_hex(8)
    data, found = question(nonce), {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.2)

        def read(until: float) -> None:
            while time.monotonic() < until:
                try:
                    raw, sender = sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError:
                    return
                try:
                    said = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(said, dict) or said.get("mas") != 1 or said.get("n") != nonce:
                    continue
                if not isinstance(said.get("id"), str) or not re.fullmatch(r"[0-9a-f]{16}", said["id"]) \
                        or type(said.get("port")) is not int or not 1 <= said["port"] <= 65535:
                    continue
                name = said.get("name") if isinstance(said.get("name"), str) else ""
                heard = said.get("heard")
                found[sender[0]] = {
                    "id": said["id"], "address": sender[0], "port": said["port"],
                    "name": "".join(c for c in name if c.isprintable())[:60] or sender[0],
                    "driven": said.get("driven") is True, "former": said.get("former") is True,
                    "found": said.get("found") is not False,
                    "heard": heard if type(heard) is int and heard >= 0 else None}

        for i, target in enumerate(targets):
            with contextlib.suppress(OSError):  # no route, broadcast refused by a tunnel
                sock.sendto(data, (target, port))
            if i % 64 == 63:
                time.sleep(0.02)
        read(time.monotonic() + timeout)
    return list(found.values())


class Finder:
    """What the network has: refreshed in the background, and when someone opens the Servers page."""

    EVERY, DEEP_EVERY = 300, 1800

    def __init__(self, cluster: Cluster, asker: Callable[[list[str]], list[dict]] = ask) -> None:
        self.cluster, self.asker = cluster, asker
        self.seen: dict[str, dict] = {}
        self.at = self.deep_at = 0.0  # wall clock of the last looks
        self.lock = threading.Lock()

    def targets(self, deep: bool) -> list[str]:
        out: list[str] = []
        own = interfaces(self.cluster.host)
        for i in own:
            net = i["network"]
            if net.prefixlen <= 30:
                out.append(str(net.broadcast_address))
            if deep and net.prefixlen < 32:  # clouds carry no broadcast between machines: asked one by one
                near = net if net.num_addresses <= MAX_SWEEP else ipaddress.ip_network(f"{i['address']}/24", strict=False)
                out += [str(ip) for ip in near.hosts()]
        for line in (self.cluster.host.read_text("/proc/net/arp") or "").splitlines()[1:]:
            address = line.split()[0] if line.split() else ""
            if is_private(address) and any(ipaddress.ip_address(address) in i["network"] for i in own):
                out.append(address)
        mine = {i["address"] for i in own}
        return list(dict.fromkeys(a for a in out if a not in mine))[:MAX_SWEEP * 2]

    def look(self, deep: bool = False, address: str | None = None) -> list[dict]:
        """Ask the network (or one address typed by a person: a VPN, another subnet)."""
        with self.lock:
            targets = [address] if address else self.targets(deep)
            now = time.time()
            if not address:
                self.at = now
                self.deep_at = now if deep else self.deep_at
            for server in self.asker(targets) if targets else []:
                if server["id"] == instance_id(self.cluster.db):
                    continue
                if server["id"] not in self.seen and self.cluster.address_known(server["address"]) is False:
                    self.cluster.db.audit("cluster", "server-found", True, detail=f"{server['name']} ({server['address']})")
                self.seen[server["id"]] = {**server, "at": now}
            self.seen = dict(sorted(((k, v) for k, v in self.seen.items() if now - v["at"] < 2 * self.DEEP_EVERY),
                                    key=lambda kv: kv[1]["at"])[-200:])
        return self.available()

    def available(self) -> list[dict]:
        """The servers found that are not in this cluster yet."""
        return sorted(({**s, "at": round(s["at"])} for s in self.seen.values()
                       if s["found"] and not self.cluster.address_known(s["address"])),
                      key=lambda s: (s["driven"], s["name"]))

    def tick(self) -> None:
        if not self.cluster.config.cluster_discoverable or self.cluster.driven_by() or self.cluster.superseded():
            return
        now = time.time()
        if now - self.at >= self.EVERY:
            self.look(deep=now - self.deep_at >= self.DEEP_EVERY)
