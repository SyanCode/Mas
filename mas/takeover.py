"""A server of the cluster takes the place of the main one, by itself when it is gone or when asked (maintenance).

Two servers that both believe they are the main one (split brain) are worse than a cluster that is down for a
while: every check below must agree, several times in a row, and in doubt nothing happens.

- the main server called nothing for ``AFTER`` seconds (later for the second in line, so the first one goes first);
- its machine neither accepts nor refuses a connection, nor answers ARP. One that is up with Mas stopped still
  serves its sites: left alone;
- this server is not the one cut off: its router or the internet answers;
- no other server heard the main one lately, and at least one of them (when there are any) can be reached;
- when the two servers are not on the same site, the public address of the main one is silent too.

The apps whose data lives on the main server (a local database, kept folders) are not started here: they would run
on empty data, and two versions of it could never be merged.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import struct
import threading
import time
from collections.abc import Callable

from mas.cluster import TOKEN_PREFIX, ClusterError, hash_token, validate_address
from mas.envcrypt import encrypt_env
from mas.vip import SETTING as VIP_SETTING
from mas.vip import VirtualIp, any_alive, arp_known, tcp_alive

log = logging.getLogger(__name__)

AFTER = 180          # seconds of silence of the main server
PER_RANK = 120       # and that many more for each server before this one in line
CONFIRM = 3          # looks in a row that must agree
EVERY = 15
HEARD_RECENTLY = 90  # another server heard the main one that recently: it is alive
MAIN_PORTS = (7070, 443, 80, 22)
WITNESSES = (("1.1.1.1", 443), ("9.9.9.9", 443))
ROUTER_SNAPSHOT = "replacement_router_snapshot"  # as `mas router switch`: undone with `mas router restore`
MAINTENANCE_SETTING = "cluster_maintenance"


def _ask(targets: list[str]) -> list[dict]:
    from mas.lan import ask
    return ask(targets)


def _find_router():
    from mas.router import discover_gateway
    return discover_gateway()


class Takeover:
    def __init__(self, cluster, vip: VirtualIp | None = None, connect: Callable[[str, int], bool] = tcp_alive,
                 asker: Callable[[list[str]], list[dict]] = _ask, find_router: Callable = _find_router,
                 zones: Callable | None = None, restart: Callable[[], None] | None = None) -> None:
        self.cluster = cluster
        self.vip = vip or VirtualIp(cluster, connect)
        self.connect, self.asker, self.find_router = connect, asker, find_router
        self.zones = zones or self._zones
        self.restart = restart or self._restart
        self.lock = threading.Lock()  # one takeover at a time
        self.agreed = 0
        self.reason = "not checked yet"

    # -- is the main server really gone? ----------------------------------------------------------------

    def gateway(self) -> str | None:
        for line in (self.cluster.host.read_text("/proc/net/route") or "").splitlines()[1:]:
            cells = line.split()
            if len(cells) > 3 and cells[1] == "00000000" and cells[2] != "00000000":
                with contextlib.suppress(ValueError, struct.error):
                    return str(ipaddress.IPv4Address(struct.pack("<I", int(cells[2], 16))))
        return None

    def host_alive(self, address: str) -> bool:
        return any_alive(address, MAIN_PORTS, self.connect) or arp_known(self.cluster.host, address)

    def online(self, main: str) -> bool:
        gateway = self.gateway()
        if gateway and gateway != main and any_alive(gateway, (53, 80, 443, 22), self.connect):
            return True
        return any(self.connect(address, port) for address, port in WITNESSES)

    def same_site(self, main: str) -> bool:
        """Both behind the same router: the main server is on the network of this server's own gateway."""
        from mas.lan import interfaces
        gateway = self.gateway()
        return gateway is not None and any(
            ipaddress.ip_address(gateway) in i["network"] and ipaddress.ip_address(main) in i["network"]
            for i in interfaces(self.cluster.host) if ipaddress.ip_address(main).version == 4)

    def _publics(self, state: dict) -> tuple[str | None, str | None]:
        from mas.dns import server_ips
        return (state.get("public") or [None])[0], server_ips(self.cluster.db, self.cluster.config)[0]

    def doubt(self, now: float | None = None) -> str | None:
        """Why this server does not take over now, or None when everything agrees that it should."""
        state = self.cluster.stored_state()
        if not state:
            return "no state received from a main server"
        order = state.get("takeover") or {}
        if order.get("auto") is not True:
            return "automatic takeover is off"
        main = (state.get("primary") or {}).get("address")
        if not main:
            return "the main server has no private address"
        now = time.monotonic() if now is None else now
        rank = order.get("rank")
        rank = rank if type(rank) is int and rank >= 0 else 0
        if now - self.cluster.heard < AFTER + rank * PER_RANK:
            return "the main server answers"
        if self.host_alive(main):
            return "the machine of the main server still answers"
        if not self.online(main):
            return "this server is cut off from the network"
        others = [s["address"] for s in state.get("servers") or []
                  if s.get("address") and s["address"] not in (main, self.cluster.address())]
        if others:
            said = self.asker(others)
            if any(s.get("heard") is not None and s["heard"] < HEARD_RECENTLY for s in said):
                return "another server still hears the main one"
            if not said and not any(self.host_alive(a) for a in others):
                return "no other server of the cluster can be reached from here"
        public, own = self._publics(state)
        if not self.same_site(main) or (public and own and public != own):
            if not public:
                return "the public address of the main server is unknown: it cannot be checked from outside"
            if public != own and any_alive(public, (443, 80, 22), self.connect):
                return "the main server still answers on its public address"
        return None

    def tick(self, now: float | None = None) -> dict | None:
        self.reason = self.doubt(now) or ""
        if self.reason:
            self.agreed = 0
            return None
        self.agreed += 1
        if self.agreed < CONFIRM:
            self.reason = "the main server is silent: checking again"
            return None
        self.agreed = 0
        return self.run()

    def status(self) -> dict:
        state = self.cluster.stored_state()
        armed = bool(state and (state.get("takeover") or {}).get("auto") is True
                     and (state.get("primary") or {}).get("address"))
        return {"armed": armed, "reason": self.reason}

    def start(self) -> None:
        def loop() -> None:
            while True:
                time.sleep(EVERY)
                try:
                    self.tick()
                except Exception:  # noqa: BLE001 - looked at again
                    self.agreed = 0
                    log.exception("takeover check failed")
        threading.Thread(target=loop, daemon=True, name="mas-takeover").start()

    # -- taking its place -------------------------------------------------------------------------------

    def _restart(self) -> None:
        def later() -> None:
            time.sleep(3)  # the answer to the former main server goes out first
            self.cluster.host.run(["systemctl", "restart", "mas"], timeout=60)
        threading.Thread(target=later, name="mas-restart").start()

    def run(self, planned: bool = False) -> dict:
        if not self.lock.acquire(blocking=False):
            raise ClusterError("a takeover is already running")
        try:
            state = self.cluster.stored_state()  # promote() erases it
            if not state:
                raise ClusterError("no state received from the main server yet")
            done = self.cluster.promote(force=True, auto=True)
            done["notes"] = [*done.get("notes", []), *self.move_traffic(state)]
            former = done.get("former_primary") or "the main server"
            held = done.get("held") or []
            text = (f"{self.cluster.name()} took the place of {former}"
                    + (" (planned)." if planned else ", which does not answer anymore.")
                    + f" Apps: {', '.join(done['apps']) or 'none'}."
                    + (f" Not started here, their data is on {former}: {', '.join(held)}." if held else "")
                    + "".join(f"\n- {n}" for n in done["notes"]))
            self.cluster.db.audit("cluster", "handover" if planned else "takeover", True, detail=text[:1000])
            if self.cluster.announce is not None:
                try:
                    self.cluster.announce(f"{self.cluster.name()} is the main server now", text)
                except Exception:  # noqa: BLE001 - the takeover goes on without the message
                    log.exception("takeover not announced")
        finally:
            self.lock.release()
        if not planned:
            self.restart()
        return done

    def move_traffic(self, state: dict) -> list[str]:
        """Bring the visitors here. What cannot be done is said, never raised: the apps start anyway."""
        notes: list[str] = []
        main = (state.get("primary") or {}).get("address")
        for step in (self._move_address, self._move_dns):
            try:
                notes += step(state, main)
            except Exception as exc:  # noqa: BLE001 - a router or a registrar answers anything
                log.exception("traffic not moved")
                notes.append(f"visitors not moved: {exc}")
        return notes

    def _move_address(self, state: dict, main: str | None) -> list[str]:
        if state.get("vip"):
            self.cluster.db.set_setting(VIP_SETTING, state["vip"])
            try:
                self.vip.claim()
            except ClusterError as exc:
                return [f"floating address: {exc}"]
            return [f"{state['vip']} is carried by this server now"]
        mine = self.cluster.address()
        if not main or not mine or ":" in main + mine or not self.same_site(main):
            return []
        from mas.router import RouterError, switch_to
        db = self.cluster.db

        def keep(mappings: list[dict]) -> None:
            if mappings and not db.get_setting(ROUTER_SNAPSHOT):
                db.set_setting(ROUTER_SNAPSHOT, json.dumps({"old": main, "replacement": mine, "mappings": mappings},
                                                           separators=(",", ":")))
        try:
            moved = switch_to(self.find_router(), main, mine, before_switch=keep)
        except RouterError as exc:
            return [f"the router still sends visitors to {main}: point its ports 80 and 443 to {mine} ({exc})"]
        return [f"{len(moved)} port(s) of the router moved to {mine}"] if moved else \
            [f"no port of the router could be moved: point its ports 80 and 443 to {mine}"]

    def _zones(self) -> dict:
        from mas.dns import zone_index
        return zone_index(self.cluster.host, self.cluster.config, self.cluster.db)[0]

    def _move_dns(self, state: dict, main: str | None) -> list[str]:
        """The records that pointed at the former main server, and only those."""
        from mas.dnsproviders import DnsError, point_domain, validate_subdomain
        old, own = self._publics(state)
        started = {a["id"] for a in self.cluster.db.list_apps() if not a.get("replica_of")}
        domains = sorted({d for a in state.get("apps") or [] if a["id"] in started
                          for d in [a.get("domain"), *(a.get("aliases") or [])] if d})
        if not domains or not old or old == own:
            return []  # same public address: the router or the floating address did it
        if not own:
            return [] if main and self.same_site(main) else [
                f"DNS not changed, the public address of this server is not set: point {', '.join(domains)} here"]
        notes, zones = [], self.zones()
        for domain in domains:
            zone = max((z for z in zones if domain == z or domain.endswith("." + z)), key=len, default=None)
            if zone is None:
                notes.append(f"{domain}: point it to {own} (its registrar is not connected)")
                continue
            try:
                sub = validate_subdomain(domain[:-len(zone)].rstrip("."))
                if any(r["type"] == "A" and r["target"] == old for r in zones[zone].records(zone, sub)):
                    point_domain(zones[zone], zone, sub, own, overwrite=True)
                    notes.append(f"{domain} points to {own} now")
            except DnsError as exc:
                notes.append(f"{domain}: point it to {own} ({exc})")
        return notes

    # -- planned: the main server hands its place over (maintenance) ----------------------------------------

    def handover(self, server_id: int, actor: str) -> dict:
        """On the main server: another one takes its place now, and this one becomes one of its servers."""
        cluster = self.cluster
        if cluster.superseded():
            raise ClusterError("this server is not the main one anymore")
        server = cluster.db.get_cluster_server(server_id)
        if server is None:
            raise ClusterError("unknown server")
        address = cluster.address()
        if not address:
            raise ClusterError("this server has no private address yet: set it on the Servers page")
        if not cluster.is_standby(server_id):
            raise ClusterError(f"{server['name']} may not take over: tick \"Can take over\" for it first")
        cluster.self_info(server)  # raises when it does not answer
        cluster._pushed.pop(server_id, None)
        cluster._push_state({server_id: server})
        if server_id not in cluster._pushed:
            raise ClusterError(f"{server['name']} did not receive the latest state: nothing was changed")
        if not self.lock.acquire(blocking=False):
            raise ClusterError("a takeover is already running")
        try:
            token = cluster.create_token(server["name"])
            try:
                self.vip.release()  # before the other one looks whether it is free
                answer = cluster._call(server, "POST", "/api/cluster/takeover", {
                    "token": token, "name": cluster.name(), "address": address, "port": cluster.config.port}, timeout=300)
                if not isinstance(answer, dict):
                    raise ClusterError(f"{server['name']}: an answer that is not an object")
            except ClusterError as exc:
                # A lost answer is not a refusal: the other server may have become the main one. It says so itself.
                with contextlib.suppress(ClusterError):
                    cluster.self_info(server)
                if not cluster.superseded():
                    self._drop_token(token)
                    with contextlib.suppress(ClusterError):
                        self.vip.claim()
                    cluster.db.audit(actor, "handover", False, detail=f"{server['name']}: {exc}"[:500])
                    raise
                answer = {"apps": [], "held": [], "domains": [], "notes": [str(exc)]}
            cluster.set_superseded(server["name"])
            cluster.forget_servers()  # the other one drives them now, and may hand the role back later
            cluster.allow_from(server["address"])
            cluster.db.audit(actor, "handover", True, detail=f"{server['name']} is the main server now")
            return {"name": server["name"], **{k: [str(x)[:300] for x in answer.get(k) or []][:200]
                                               for k in ("apps", "held", "domains", "notes")}}
        finally:
            self.lock.release()

    def _drop_token(self, token: str) -> None:
        with self.cluster.db.tx() as c:
            c.execute("DELETE FROM cluster_tokens WHERE token_hash = ?", (hash_token(token),))

    def accept_handover(self, body: dict) -> dict:
        """On the other server: the main one asked it (a signed call) to take its place."""
        cluster = self.cluster
        state = cluster.stored_state()
        if not state:
            raise ClusterError("this server has not received the state of the main one: it cannot take over")
        token, port = body.get("token"), body.get("port")
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or not 20 <= len(token) <= 200 \
                or type(port) is not int or not 1 <= port <= 65535:
            raise ClusterError("invalid request")
        address = validate_address(str(body.get("address") or ""))
        if address != (state.get("primary") or {}).get("address"):
            raise ClusterError("that address is not the one of the main server")
        name = "".join(c for c in str(body.get("name") or "") if c.isprintable()).strip()[:60] or address
        done = self.run(planned=True)
        try:
            url = f"http://{f'[{address}]' if ':' in address else address}:{port}"
            for known in cluster.db.list_cluster_servers():
                if known["url"] == url or known["address"] == address:
                    cluster.db.delete_cluster_server(known["id"])
            sid = cluster.db.add_cluster_server(name, url, encrypt_env(cluster._fernet(), {"token": token}), address)
            cluster.welcome_former(sid, address, deploy=False)  # deployed there when its maintenance ends
            try:
                raw = json.loads(cluster.db.get_setting(MAINTENANCE_SETTING) or "{}")
            except ValueError:
                raw = {}
            raw = raw if isinstance(raw, dict) else {}
            raw[str(sid)] = {"since": time.time(), "by": name}
            cluster.db.set_setting(MAINTENANCE_SETTING, json.dumps(raw))
        finally:
            self.restart()  # promoted: whatever happened since, it starts as the main server
        return {k: done.get(k) or [] for k in ("apps", "held", "notes", "domains")}
