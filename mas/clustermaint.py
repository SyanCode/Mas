"""Maintenance of the servers of a cluster: which ones can stop, together or one after the other, and the traffic
moved away from them first.

A server in maintenance keeps its copies, but nginx on the main server stops sending them requests: the ones being
answered finish (an nginx reload ends the old workers gracefully). Before that, Mas checks that the servers left
hold the load: enough of them, enough CPU, enough free memory, and every balanced app still on enough servers. When
they cannot all stop at once, ``plan`` gives the order: a wave, back in service, then the next one.

The main server (id 0) receives the visitors and drives the others: it stops last and alone, after handing its role
over to a server that can take its place.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from mas.cluster import Cluster, ClusterError
from mas.deploy import DeployError

MAIN = 0                                 # the id of this server in plans
MAINTENANCE_SETTING = "cluster_maintenance"  # {server id: {"since", "by"}}, read by Cluster.in_maintenance
DRAINED_SETTING = "cluster_drained"      # {app id: {server id: {"backends": [...], "sha": live commit}}}
RATIO_SETTING = "cluster_min_servers"    # percent of the servers that must stay in service
DEFAULT_RATIO = 50
MAX_LOAD = 0.9                           # load per core the servers left may reach
MIN_FREE_MB = 256                        # memory each of them must still have


def _host_of(backend: str) -> str:
    return backend.rsplit(":", 1)[0].strip("[]")


class ClusterMaintenance:
    def __init__(self, cluster: Cluster, handover: Callable[[int, str], dict] | None = None) -> None:
        self.cluster, self.db, self.handover = cluster, cluster.db, handover
        self.lock = threading.RLock()

    # -- settings ----------------------------------------------------------------------------------------

    def min_ratio(self) -> int:
        try:
            value = int(self.db.get_setting(RATIO_SETTING) or DEFAULT_RATIO)
        except ValueError:
            return DEFAULT_RATIO
        return value if 1 <= value <= 100 else DEFAULT_RATIO

    def set_min_ratio(self, percent: int, actor: str) -> None:
        if type(percent) is not int or not 1 <= percent <= 100:
            raise ClusterError("the share of servers to keep goes from 1 to 100 %")
        self.db.set_setting(RATIO_SETTING, str(percent))
        self.db.audit(actor, "cluster-min-servers", True, detail=f"{percent} %")

    def _drained(self) -> dict[str, dict]:
        try:
            raw = json.loads(self.db.get_setting(DRAINED_SETTING) or "{}")
        except ValueError:
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save_drained(self, drained: dict) -> None:
        kept = {app: servers for app, servers in drained.items() if servers}
        self.db.set_setting(DRAINED_SETTING, json.dumps(kept) if kept else None)

    def _save_maintenance(self, current: dict[int, dict]) -> None:
        self.db.set_setting(MAINTENANCE_SETTING, json.dumps({str(k): v for k, v in current.items()}) if current else None)

    # -- what the cluster looks like now -------------------------------------------------------------------

    def _look(self) -> dict[int, dict]:
        """Every server by id (0: this one), with what it says about itself right now."""
        servers = self.db.list_cluster_servers()

        def probe(server: dict) -> dict | None:
            try:
                return self.cluster.self_info(server, timeout=6)
            except ClusterError:
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            infos = list(pool.map(probe, servers))
        paused = self.cluster.in_maintenance()
        nodes = {MAIN: self._node(MAIN, self.cluster.name(), self.cluster.info(), False)}
        for server, info in zip(servers, infos):
            nodes[server["id"]] = self._node(server["id"], server["name"], info, server["id"] in paused)
        return nodes

    @staticmethod
    def _node(sid: int, name: str, info: dict | None, paused: bool) -> dict:
        info = info or {}
        load = [x for x in (info.get("load") or [])[:2] if isinstance(x, (int, float))]
        return {"id": sid, "name": name, "up": bool(info), "paused": paused, "cpus": info.get("cpus") or None,
                "load": max(load) if load else None, "free_mb": (info.get("memory") or {}).get("available_mb"),
                "apps": info.get("apps") or []}

    @staticmethod
    def _active(nodes: dict[int, dict]) -> set[int]:
        return {i for i, n in nodes.items() if n["up"] and not n["paused"]}

    def _successor(self, nodes: dict[int, dict], without: set[int]) -> int | None:
        """The server that can become the main one: it answers, may take over and has received the state."""
        able = [i for i in self._active(nodes) - without - {MAIN}
                if self.cluster.is_standby(i) and self.cluster.state_sent.get(i)]
        return max(able, key=lambda i: (nodes[i]["free_mb"] or 0, -i), default=None)

    @staticmethod
    def _load_percent(nodes: dict[int, dict], active: set[int], remaining: set[int]) -> int | None:
        """Load per core once the servers left carry everything, in percent (None: not known)."""
        if not remaining or any(nodes[i]["load"] is None for i in active) \
                or any(not nodes[i]["cpus"] for i in remaining):
            return None
        return round(100 * sum(nodes[i]["load"] for i in active) / sum(nodes[i]["cpus"] for i in remaining))

    def _check(self, nodes: dict[int, dict], leaving: set[int], force: bool = False) -> tuple[str | None, int | None]:
        """(why ``leaving`` cannot stop now or None, load percent of the servers left)."""
        active = self._active(nodes)
        remaining = active - leaving
        load = self._load_percent(nodes, active, remaining)
        if not remaining:
            return "no server would be left in service", load
        if MAIN in leaving and self._successor(nodes, leaving) is None:
            return ("no other server can take the place of the main server: one must answer, be allowed to take over "
                    "and have received its state"), load
        if force or not active & leaving:  # a server already silent takes nothing away
            return None, load
        ratio = self.min_ratio()
        if 100 * len(remaining) < ratio * len(nodes):
            return (f"only {len(remaining)} of {len(nodes)} servers would stay in service, and at least {ratio} % "
                    "must"), load
        for app in self.db.list_apps():
            hosts = {MAIN, *(i for i in json.loads(app.get("cluster") or "[]") if i in nodes)}
            if len(hosts) > 1 and hosts & active & leaving and MAIN not in leaving \
                    and 100 * len(hosts & remaining) < ratio * len(hosts):
                return (f"{app['name']} would run on only {len(hosts & remaining)} of its {len(hosts)} servers, and "
                        f"at least {ratio} % must stay"), load
        if load is not None and load > MAX_LOAD * 100:
            return (f"the servers left would be overloaded: {load} % of their CPU, {round(MAX_LOAD * 100)} % at "
                    "most"), load
        short = [nodes[i] for i in sorted(remaining) if nodes[i]["free_mb"] is not None
                 and nodes[i]["free_mb"] < MIN_FREE_MB]
        if short:
            return (f"{short[0]['name']} has only {short[0]['free_mb']} MB of memory left, {MIN_FREE_MB} MB are "
                    "needed to carry more"), load
        return None, load

    def _warnings(self, nodes: dict[int, dict], leaving: set[int]) -> list[str]:
        """What lives on these servers only, and stops with them."""
        out = []
        for sid in sorted(leaving - {MAIN}):
            node = nodes[sid]
            if not node["up"]:
                out.append(f"{node['name']} does not answer already")
                continue
            alone = [a.get("name") or a["id"] for a in node["apps"] if not a.get("replica_of")]
            if alone:
                out.append(f"Down while {node['name']} is stopped (they run there only): {', '.join(alone)}")
        if MAIN in leaving:
            name, alone = nodes[MAIN]["name"], []
            for app in self.db.list_apps():
                if app.get("replica_of"):
                    continue
                if app["mode"] != "managed":
                    alone.append(app["name"])
                elif self.cluster.local_data(app):
                    alone.append(f"{app['name']} (its data is on this server)")
            if alone:
                out.append(f"Down while {name} is stopped (they run there only): {', '.join(alone)}")
            out.append(f"Databases, containers and sites that Mas did not deploy on {name} stop with it")
        return out

    # -- the order to stop servers in ----------------------------------------------------------------------

    def plan(self, ids: list[int]) -> dict:
        nodes = self._look()
        unknown = [i for i in ids if i not in nodes]
        if unknown:
            raise ClusterError(f"unknown servers: {unknown}")
        blocked, waves = [], []

        def block(sid: int, reason: str) -> None:
            blocked.append({"id": sid, "name": nodes[sid]["name"], "reason": reason})

        wanted = []
        for sid in dict.fromkeys(ids):
            if nodes[sid]["paused"]:
                block(sid, "already in maintenance")
            elif sid != MAIN:
                wanted.append(sid)
        wanted.sort(key=lambda i: (nodes[i]["load"] or 0, i))

        def add(wave: list[int]) -> None:
            left = self._active(nodes) - set(wave)
            waves.append({"servers": [{"id": i, "name": nodes[i]["name"]} for i in wave],
                          "remaining": [nodes[i]["name"] for i in sorted(left)],
                          "load_percent": self._check(nodes, set(wave))[1],
                          "warnings": self._warnings(nodes, set(wave))})

        while wanted:
            wave: list[int] = []
            for sid in wanted:
                if self._check(nodes, {*wave, sid})[0] is None:
                    wave.append(sid)
            if not wave:
                for sid in wanted:
                    block(sid, self._check(nodes, {sid})[0] or "")
                break
            add(wave)
            wanted = [i for i in wanted if i not in wave]
        if MAIN in ids:
            reason, _ = self._check(nodes, {MAIN})
            if reason is None:
                add([MAIN])
            else:
                block(MAIN, reason)
        return {"waves": waves, "blocked": blocked, "all_at_once": len(waves) == 1 and not blocked}

    def what_if(self) -> list[dict]:
        """For each server: would the others hold if it stopped right now?"""
        nodes = self._look()
        out = []
        for sid, node in sorted(nodes.items()):
            reason, load = self._check(nodes, {sid})
            out.append({"id": sid, "name": node["name"], "ok": reason is None, "reason": reason, "load_percent": load})
        return out

    # -- in and out of service -----------------------------------------------------------------------------

    def start(self, ids: list[int], force: bool, actor: str) -> dict:
        """Take servers out of service. ``force`` accepts an overload, never an empty cluster."""
        with self.lock:
            nodes, leaving = self._look(), set(ids)
            if not leaving:
                raise ClusterError("choose at least one server")
            unknown = sorted(leaving - set(nodes))
            if unknown:
                raise ClusterError(f"unknown servers: {unknown}")
            already = [nodes[i]["name"] for i in sorted(leaving) if nodes[i]["paused"]]
            if already:
                raise ClusterError(f"already in maintenance: {', '.join(already)}")
            if MAIN in leaving and len(leaving) > 1:
                raise ClusterError("the main server stops alone, after the others are back")
            reason, _ = self._check(nodes, leaving, force)
            names = ", ".join(nodes[i]["name"] for i in sorted(leaving))
            if reason:
                self.db.audit(actor, "maintenance-start", False, detail=f"{names}: {reason}"[:500])
                raise ClusterError(reason)
            if MAIN in leaving:
                if self.handover is None:
                    raise ClusterError("this server cannot hand its role over")
                successor = self._successor(nodes, leaving)
                result = self.handover(successor, actor)
                self.db.audit(actor, "maintenance-start", True,
                              detail=f"{names}: role handed over to {nodes[successor]['name']}")
                return {"servers": [MAIN], "successor": {"id": successor, "name": nodes[successor]["name"]}, **result}
            before = self.cluster.in_maintenance()
            # written first: a deploy finishing meanwhile, or the failover, must leave these servers alone
            self._save_maintenance({**before, **{i: {"since": time.time(), "by": actor} for i in leaving}})
            try:
                drained = self._drain(leaving)
            except Exception as exc:
                self._undrain(leaving)
                self._save_maintenance(before)
                self.db.audit(actor, "maintenance-start", False, detail=f"{names}: {exc}"[:500])
                if isinstance(exc, ClusterError):
                    raise
                raise ClusterError(f"nginx could not be changed, nothing was stopped: {exc}") from None
            self.db.audit(actor, "maintenance-start", True,
                          detail=f"{names}{' (forced)' if force else ''}: {len(drained)} app(s) drained")
            return {"servers": sorted(leaving), "drained": drained, "warnings": self._warnings(nodes, leaving)}

    def _live_sha(self, app: dict) -> str | None:
        release = self.db.get_release(app["current_release"]) if app.get("current_release") else None
        return (release or {}).get("sha")

    def _set_backends(self, app: dict, backends: list[str]) -> None:
        """Change the copies nginx uses; the previous ones are put back when nginx refuses."""
        previous = app.get("cluster_backends")
        self.db.update_app(app["id"], cluster_backends=json.dumps(backends) if backends else None)
        try:
            self.cluster.deployer.refresh_vhost(app["id"])
        except Exception as exc:  # noqa: BLE001 - nginx, a full disk: said with the name of the app
            self.db.update_app(app["id"], cluster_backends=previous)
            raise ClusterError(f"{app['name']}: {exc}") from None

    def _drain(self, ids: set[int]) -> list[str]:
        """No more requests to the copies on these servers. Safe to call again."""
        addresses = {s["address"]: s["id"] for s in self.db.list_cluster_servers() if s["id"] in ids and s["address"]}
        done = []
        for app in self.db.list_apps():
            backends = json.loads(app.get("cluster_backends") or "[]")
            keep = [b for b in backends if _host_of(b) not in addresses]
            if keep == backends:
                continue
            drained = self._drained()
            for host, sid in addresses.items():
                gone = [b for b in backends if _host_of(b) == host]
                if gone:
                    drained.setdefault(app["id"], {})[str(sid)] = {"backends": gone, "sha": self._live_sha(app)}
            self._save_drained(drained)
            self._set_backends(app, keep)
            done.append(app["id"])
        return done

    def _undrain(self, ids: set[int]) -> None:
        """A start that failed half way: the apps already drained get their copies back."""
        drained = self._drained()
        for app_id, servers in drained.items():
            back = [b for i in ids for b in servers.pop(str(i), {}).get("backends", [])]
            app = self.db.get_app(app_id)
            if back and app is not None:
                current = json.loads(app.get("cluster_backends") or "[]")
                try:
                    self._set_backends(app, list(dict.fromkeys([*current, *back])))
                except ClusterError as exc:
                    self.db.audit("cluster", "maintenance-undo", False, service_id=app_id, detail=str(exc)[:500])
        self._save_drained(drained)

    def enforce(self) -> list[str]:
        """Called by the background loop: a deploy that was running when a maintenance started may have put the
        copies of that server back in nginx."""
        with self.lock:
            paused = set(self.cluster.in_maintenance())
            return self._drain(paused) if paused else []

    def end(self, server_id: int, actor: str) -> dict:
        """Back in service: its copies receive requests again, at once when they run the live version, after a
        deploy of that version otherwise."""
        with self.lock:
            current = self.cluster.in_maintenance()
            server = self.db.get_cluster_server(server_id)
            if server is None:
                raise ClusterError("unknown server")
            if server_id not in current:
                raise ClusterError(f"{server['name']} is not in maintenance")
            info = self.cluster.self_info(server, timeout=10)  # raises when it does not answer
            copies = {a["id"]: a for a in info.get("apps") or [] if a.get("replica_of")}
            drained = self._drained()
            stash = {app_id: servers.pop(str(server_id)) for app_id, servers in drained.items()
                     if str(server_id) in servers}
            self._save_maintenance({k: v for k, v in current.items() if k != server_id})
            self._save_drained(drained)
            restored, deploying, notes = [], [], []
            for app in self.db.list_apps():
                if server_id not in json.loads(app.get("cluster") or "[]"):
                    continue
                sha, copy = self._live_sha(app), copies.get(app["id"]) or {}
                if not sha:
                    continue  # never deployed: nothing to put back
                back = [b for b in stash.get(app["id"], {}).get("backends", []) if _host_of(b) == server["address"]]
                if back and copy.get("sha") == sha and copy.get("status") == "live":
                    now = json.loads(app.get("cluster_backends") or "[]")
                    try:
                        self._set_backends(app, list(dict.fromkeys([*now, *back])))
                        restored.append(app["id"])
                        continue
                    except ClusterError as exc:
                        notes.append(str(exc))
                try:
                    self.cluster.deployer.enqueue(app["id"], "cluster", actor, sha=sha)
                    deploying.append(app["id"])
                except (DeployError, ValueError) as exc:
                    notes.append(f"{app['name']}: {exc}")
            self.db.audit(actor, "maintenance-end", not notes, detail=f"{server['name']}: {len(restored)} restored, "
                          f"{len(deploying)} deployed again{'; ' + '; '.join(notes) if notes else ''}"[:500])
            return {"restored": restored, "deploying": deploying, "notes": notes}
