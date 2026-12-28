"""One update for the whole cluster: the other servers first, one at a time, then this one.

A server that is asked to update runs its own ``mas self-update`` (the official repository, never code sent by the
main server) and puts its previous version back by itself when the new one does not answer. When that happens on one
of them, everything stops there: the main server keeps the version that works. A server that cannot be asked (off,
in maintenance, or with a Mas too old to know this call) is left out and named.
"""

from __future__ import annotations

import json
import threading
import time

from mas.cluster import Cluster, ClusterError
from mas.webupdate import Updater, UpdateError

SETTING = "update_cluster"  # JSON {"phase": "peers" | "stopped" | "self", "lines": [...]}
DEADLINE = 25 * 60          # seconds for one server: a small one builds the dashboard slowly
SILENT = 5 * 60             # seconds it may stay unreachable while it restarts
SEEN_TTL = 300


def _clean(value, limit: int = 300) -> str:
    return "".join(c for c in value if c.isprintable())[:limit] if isinstance(value, str) else ""


class ClusterUpdate:
    def __init__(self, cluster: Cluster, updater: Updater, poll_every: float = 3.0) -> None:
        self.cluster, self.updater, self.db, self.poll_every = cluster, updater, cluster.db, poll_every
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self._seen: tuple[float, list[str]] | None = None
        self._looking = threading.Lock()

    # -- state kept across the restart of this server ----------------------------------------------------

    def _load(self) -> dict:
        try:
            saved = json.loads(self.db.get_setting(SETTING) or "{}")
        except ValueError:
            return {}
        return saved if isinstance(saved, dict) else {}

    def _save(self, phase: str, lines: list[str]) -> None:
        self.db.set_setting(SETTING, json.dumps({"phase": phase, "lines": lines[-60:]}))

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def servers(self) -> list[dict]:
        if self.cluster.driven_by() or self.cluster.superseded():
            return []
        return self.cluster.db.list_cluster_servers()

    # -- what the Updates card shows -----------------------------------------------------------------------

    def status(self, base: dict) -> dict:
        names = [s["name"] for s in self.servers()]
        return {**base, "busy": base["busy"] or self.running(), "servers": names,
                "servers_behind": self._behind() if names else []}

    def _behind(self) -> list[str]:
        """Servers on another version than this one, as last seen; looked at in the background."""
        if (self._seen is None or time.monotonic() - self._seen[0] > SEEN_TTL) and self._looking.acquire(blocking=False):
            threading.Thread(target=self._look, daemon=True, name="cluster-versions").start()
        return self._seen[1] if self._seen else []

    def _look(self) -> None:
        try:
            mine, found = self.cluster.source_sha(), []
            for server in self.servers():
                try:
                    theirs = self.cluster.self_info(server).get("sha")
                except ClusterError:
                    continue
                if mine and theirs and theirs != mine:
                    found.append(server["name"])
            self._seen = (time.monotonic(), found)
        finally:
            self._looking.release()

    # -- the update ------------------------------------------------------------------------------------------

    def start(self, actor: str) -> dict:
        with self.lock:
            if self.running() or self.updater.status_busy():
                raise UpdateError("an update is already running")
            servers = self.servers()
            self._seen = None
            if not servers:
                self.db.set_setting(SETTING, None)
                return self.updater.start(actor)
            self._save("peers", [])
            self.thread = threading.Thread(target=self._run, args=(servers, actor), daemon=True, name="cluster-update")
            self.thread.start()
        return {"started": True}

    def _run(self, servers: list[dict], actor: str) -> None:
        lines: list[str] = []

        def say(text: str, phase: str = "peers") -> None:
            lines.append(text)
            self._save(phase, lines)

        try:
            resting = self.cluster.in_maintenance()
            for server in servers:
                if server["id"] in resting:
                    say(f"{server['name']}: in maintenance, left out")
                    continue
                say(f"{server['name']}: updating…")
                try:
                    self.cluster._call(server, "POST", "/api/cluster/update", timeout=30)
                except ClusterError as exc:
                    reason = str(exc).lower()
                    if reason.endswith(("not found", "not allowed", "http 404", "http 405")):
                        say(f"{server['name']}: its Mas is too old to be updated from here, left out. On that server, "
                            "once: sudo mas self-update")
                        continue
                    if "already running" not in reason:
                        say(f"left out: {_clean(str(exc))}")
                        continue
                problem = self._follow(server)
                self.db.audit(actor, "mas-update", problem is None, detail=f"{server['name']}: {problem or 'updated'}"[:500])
                if problem:
                    say(f"{server['name']}: the update failed: {problem}")
                    say("Stopped here: this server keeps its version. To update it alone: sudo mas self-update", "stopped")
                    return
                say(f"{server['name']}: updated")
            say(f"{self.cluster.name()}: updating…")
            self.updater.start(actor)
            self._save("self", lines)
        except Exception as exc:  # noqa: BLE001 - shown in the dialog, never a thread that dies in silence
            say(f"failed: {_clean(str(exc))}", "stopped")

    def _follow(self, server: dict) -> str | None:
        """Wait for a server that started its update. None once it answers on the new version, else why not."""
        started = heard = time.monotonic()
        while time.monotonic() - started < DEADLINE:
            time.sleep(self.poll_every)
            try:
                got = self.cluster._call(server, "GET", "/api/cluster/update", timeout=10)
            except ClusterError:  # it restarts during its update
                if time.monotonic() - heard > SILENT:
                    return "it does not answer anymore"
                continue
            heard = time.monotonic()
            state = got.get("state") if isinstance(got, dict) else None
            if state == "done":
                return None
            if state != "running":
                last = str(got.get("log") or "").strip().split("\n")[-1] if isinstance(got, dict) else ""
                return _clean(last) or "no reason given"
        return "it takes too long"

    def progress(self) -> dict:
        saved = self._load()
        phase, lines = saved.get("phase"), [str(x) for x in saved.get("lines") or []]
        if phase == "peers":
            if self.running():
                return {"state": "running", "log": "\n".join(lines)}
            return {"state": "failed", "log": "\n".join([*lines, "interrupted: Mas restarted meanwhile. Start it again."])}
        if phase == "stopped":
            return {"state": "failed", "log": "\n".join(lines)}
        own = self.updater.progress()
        return {**own, "log": "\n".join([*lines, own["log"]]).strip()} if phase == "self" else own
