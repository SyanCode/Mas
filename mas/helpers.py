"""What an app declares in ``mas.json``, at the root of its code: the memory it needs, and a *helper*, a second process
of the same repository that takes heavy work (transcoding, transcription…) to the other servers of the cluster.

    {
      "memory_mb": 3072,
      "always_on": true,
      "helper": {"build": "sh scripts/build_helper.sh", "start": ".venv/bin/python -m app.helper", "memory_mb": 6144}
    }

An app that keeps its data on its server (SQLite, uploads) cannot have copies (mas.balance), but its helper can: it
keeps nothing and asks the app for work. Mas runs one on every other server that answers, at the commit that is live,
builds it again after a deploy, on a server that joins or comes back, and removes it with the app. Nothing to set up:

- the app gets ``MAS_HELPER_TOKEN``;
- the helper gets the same one, ``MAS_MAIN_URL`` (the public address of the app) and ``MAS_MAIN_ADDRESS`` (the main
  server on the private network, to reach it without going through the router).

The helper never receives the variables of the app: no secret but that token, made for this, leaves the main server. So
any server a person joined may run one, and an API token may turn helpers on or off.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from typing import Any, Callable

from mas.cluster import BUILD_TIMEOUT, Cluster, ClusterError
from mas.deploy import PROXY_TYPES, DeployError, ReleaseLog, app_resources, validate_commands
from mas.envcrypt import decrypt_env, encrypt_env
from mas.models import ServiceType

log = logging.getLogger(__name__)
FILE = "mas.json"
SUFFIX = "-helper"
SETTING = "helpers:"        # helpers:<app id> = {"off", "token", "declared", "servers": {id: {...}}}
MIN_FREE_MB = 512           # free memory a server needs to receive a helper
RETRY_AFTER = 1800          # seconds before a helper that failed is built again
MIN_MB, MAX_MB = 64, 65536


class ManifestError(ValueError):
    pass


def helper_id(app_id: str) -> str:
    """The id of the helper on the other servers (app ids have 24 characters at most)."""
    if len(app_id) + len(SUFFIX) <= 24:
        return app_id + SUFFIX
    return f"{app_id[:10].rstrip('-')}-{hashlib.sha256(app_id.encode()).hexdigest()[:6]}{SUFFIX}"


def parse(text: str) -> dict:
    """The part of mas.json Mas knows, checked. Unknown keys are ignored."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ManifestError(f"not valid JSON ({exc})") from None
    if not isinstance(data, dict):
        raise ManifestError("an object is expected")

    def memory(value: Any, what: str) -> int | None:
        if value is None:
            return None
        if type(value) is not int or not MIN_MB <= value <= MAX_MB:
            raise ManifestError(f"{what}: a number of MB between {MIN_MB} and {MAX_MB}")
        return value

    out: dict = {"memory_mb": memory(data.get("memory_mb"), "memory_mb"), "always_on": data.get("always_on") is True}
    helper = data.get("helper")
    if helper is not None:
        if not isinstance(helper, dict) or not isinstance(helper.get("start"), str) or not helper["start"].strip():
            raise ManifestError("helper: a start command is needed")
        build = helper.get("build")
        if build is not None and not isinstance(build, str):
            raise ManifestError("helper: build is a command")
        try:
            validate_commands(build or None, helper["start"].strip(), "")
        except DeployError as exc:
            raise ManifestError(f"helper: {exc}") from None
        out["helper"] = {"build": build or None, "start": helper["start"].strip(),
                         "memory_mb": memory(helper.get("memory_mb"), "helper.memory_mb")}
    return out


class Helpers:
    def __init__(self, cluster: Cluster) -> None:
        self.cluster, self.db, self.deployer, self.host = cluster, cluster.db, cluster.deployer, cluster.host
        self.guard = threading.Lock()    # one change of a setting at a time
        self.running = threading.Lock()  # one round at a time
        self.poll = 3.0
        self.deployer.declared = self.on_deploy
        self.deployer.after_live.append(lambda app_id: self.kick())
        self.deployer.on_removed.append(self._removed)
        cluster.on_watch.append(self.kick)

    # -- what is stored ----------------------------------------------------------------

    def state(self, app_id: str) -> dict:
        try:
            value = json.loads(self.db.get_setting(SETTING + app_id) or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def _change(self, app_id: str, change: Callable[[dict], None]) -> dict:
        with self.guard:
            value = self.state(app_id)
            change(value)
            self.db.set_setting(SETTING + app_id, json.dumps(value) if value else None)
            return value

    def _removed(self, app_id: str) -> None:
        """A new app of the same name starts from nothing; the helpers of this one go at the next round."""
        self.db.set_setting(SETTING + app_id, None)
        self.kick()

    def always_on(self, app_id: str) -> bool:
        return bool((self.state(app_id).get("declared") or {}).get("always_on"))

    def declared_memory(self, app_id: str) -> int:
        return (self.state(app_id).get("declared") or {}).get("memory_mb") or 0

    # -- a deploy of the app on this server ---------------------------------------------

    def _total_mb(self) -> int:
        found = re.search(r"^MemTotal:\s+(\d+)", self.host.read_text("/proc/meminfo") or "", re.M)
        return int(found.group(1)) // 1024 if found else 0

    def on_deploy(self, app: dict, release: str, rlog: ReleaseLog) -> dict[str, str]:
        """Reads mas.json of the release about to go live, applies what it asks for this server, and returns the
        variables to add to the app. Never stops a deploy: a wrong file is said in its log."""
        if app.get("replica_of") or app.get("environment") == "preview":
            return {}
        from mas.balance import _read  # never through a link of the repository
        folder = os.path.realpath(self.host.real(release))
        code = os.path.realpath(os.path.join(folder, (app.get("root_dir") or "").strip("/")))
        text = _read(os.path.join(code, FILE)) if code == folder or code.startswith(folder + os.sep) else ""
        known = self.state(app["id"])
        if not text:
            if known.get("declared"):
                self._change(app["id"], lambda v: v.pop("declared", None))
            return {}
        try:
            new = parse(text)
        except ManifestError as exc:
            rlog.line(f"warning: {FILE} ignored: {exc}")
            return {}
        rlog.step(f"Reading {FILE}")
        self._resources(app, new, known.get("declared") or {}, rlog)
        token = secrets.token_urlsafe(32)

        def save(value: dict) -> None:
            value["declared"] = new
            if new.get("helper") and "token" not in value:
                value["token"] = encrypt_env(self.cluster._fernet(), {"token": token})

        value = self._change(app["id"], save)
        if not new.get("helper"):
            return {}
        if not app.get("domain"):
            rlog.line("warning: a helper reaches the app through its domain, and this app has none: no helper")
            return {}
        rlog.line("helper: built on the other servers of the cluster once this version is live"
                  + (" (turned off)" if value.get("off") else ""))
        env = {"MAS_HELPER_TOKEN": self._token(value)}
        rlog.hide(env)
        return env

    def _token(self, value: dict) -> str:
        return decrypt_env(self.cluster._fernet(), value["token"])["token"]

    def _resources(self, app: dict, new: dict, old: dict, rlog: ReleaseLog) -> None:
        """Only when the file changes: a value a person chose since stays."""
        res = dict(app_resources(app))
        wanted = new.get("memory_mb")
        if wanted and wanted != old.get("memory_mb") and res.get("memory_mb"):
            total = self._total_mb()
            most = min(wanted, total // 2) if total else wanted  # an app never asks for more than half of the server
            if most > res["memory_mb"]:
                rlog.line(f"memory limit raised from {res['memory_mb']} to {most} MB"
                          + (f" ({wanted} asked, half of the server at most)" if most < wanted else ""))
                res["memory_mb"] = most
        if new.get("always_on") and not old.get("always_on") and res.pop("sleep_after_min", None):
            rlog.line("sleep turned off: this app works without visits")
        if res != app_resources(app):
            app["resources"] = json.dumps(res) if res else None  # the units of this deploy are written from it
            self.db.update_app(app["id"], resources=app["resources"])
            self.db.audit("deploy", "app-resources", True, service_id=app["id"], detail=f"{FILE}: {json.dumps(res)}")

    # -- the other servers ---------------------------------------------------------------

    def kick(self) -> None:
        """A round in the background: a build takes minutes and must not hold the failover of the cluster."""
        if not self.db.list_cluster_servers() or self.running.locked():
            return
        threading.Thread(target=self._safely, daemon=True, name="mas-helpers").start()

    def _safely(self) -> None:
        try:
            self.round()
        except Exception:  # noqa: BLE001 - the next round tries again
            log.exception("helpers of the cluster")

    def _wanted(self) -> dict[str, dict]:
        """{helper id: {app, sha, spec, ...}} of the apps that are live here and declare one."""
        out = {}
        for app in self.db.list_apps():
            value = self.state(app["id"])
            helper = (value.get("declared") or {}).get("helper")
            if not helper or value.get("off") or not value.get("token") or not app.get("domain") \
                    or app["mode"] != "managed" or app.get("replica_of") or ServiceType(app["type"]) not in PROXY_TYPES:
                continue
            live = self.db.get_release(app["current_release"]) if app["current_release"] else None
            if not live or not live.get("sha"):
                continue
            out[helper_id(app["id"])] = {"app": app, "live": live, "helper": helper, "env": {
                "MAS_HELPER_TOKEN": self._token(value), "MAS_MAIN_URL": f"https://{app['domain']}",
                **({"MAS_MAIN_ADDRESS": self.cluster.address()} if self.cluster.address() else {})}}
        return out

    @staticmethod
    def _print(want: dict) -> str:
        """Changes when the helper must be built again, commit left aside."""
        app = want["app"]
        kept = [want["helper"], want["env"], app["repo"], app["branch"], app["type"], app.get("root_dir")]
        return hashlib.sha256(json.dumps(kept, sort_keys=True).encode()).hexdigest()[:16]

    def round(self, now: float | None = None) -> list[str]:
        """Every other server that answers runs the helpers it should, and no other."""
        if self.cluster.driven_by() or self.cluster.superseded() or not self.running.acquire(blocking=False):
            return []
        try:
            now, notes, jobs = now or time.time(), [], []
            wanted, resting = self._wanted(), self.cluster.in_maintenance()
            here = {a["id"] for a in self.db.list_apps()}
            for server in self.db.list_cluster_servers():
                try:
                    info = self.cluster.self_info(server)
                except ClusterError:
                    continue  # silent: built again when it is back
                there = {a["id"]: a for a in info["apps"] if a.get("replica_of")}
                for hid, copy in there.items():
                    if hid.endswith(SUFFIX) and hid not in wanted and hid not in here \
                            and copy["replica_of"] == self.cluster.name():
                        try:
                            self.cluster._call(server, "DELETE", f"/api/cluster/copies/{hid}", timeout=120)
                            notes.append(f"{hid}: removed from {server['name']}")
                        except ClusterError as exc:
                            notes.append(str(exc))
                if server["id"] in resting:
                    continue
                for hid, want in wanted.items():
                    seen = (self.state(want["app"]["id"]).get("servers") or {}).get(str(server["id"])) or {}
                    same = seen.get("sha") == want["live"]["sha"] and seen.get("print") == self._print(want)
                    if same and seen.get("status") == "live" and there.get(hid, {}).get("sha") == want["live"]["sha"]:
                        continue
                    if same and seen.get("status") == "failed" and now - seen.get("at", 0) < RETRY_AFTER:
                        continue
                    free = info["memory"].get("available_mb")
                    if hid not in there and free is not None and free < MIN_FREE_MB:
                        self._note(want, server, "failed", now, f"only {int(free)} MB of memory free there")
                        continue
                    jobs.append((server, hid, want, info["memory"].get("total_mb")))
            threads = [threading.Thread(target=self._build, args=(*job, notes), daemon=True) for job in jobs]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            return notes
        finally:
            self.running.release()

    def _note(self, want: dict, server: dict, status: str, now: float, error: str | None = None) -> None:
        def save(value: dict) -> None:
            value.setdefault("servers", {})[str(server["id"])] = {
                "status": status, "error": (error or "")[:500] or None, "sha": want["live"]["sha"],
                "print": self._print(want), "at": now}
        self._change(want["app"]["id"], save)

    def _build(self, server: dict, hid: str, want: dict, total_mb: float | None, notes: list[str]) -> None:
        app, live, helper, revoke = want["app"], want["live"], want["helper"], lambda: None
        self._note(want, server, "building", time.time())
        error: str | None = "timed out"
        try:
            gh = self.deployer.client_for(app)
            token, revoke = gh.clone_token(app["installation_id"] or gh.installation_for(app["repo"]), app["repo"])
            memory = helper.get("memory_mb")
            if memory and total_mb:
                memory = max(MIN_MB, min(memory, int(total_mb * 3 // 4)))
            started = self.cluster._call(server, "PUT", f"/api/cluster/copies/{hid}", {
                "leader": self.cluster.name(), "sha": live["sha"], "git_token": token,
                "message": live.get("message"), "author": live.get("author"),
                "spec": {"name": hid, "repo": app["repo"], "branch": app["branch"], "type": app["type"],
                         "build_command": helper["build"], "start_command": helper["start"],
                         "root_dir": app["root_dir"], "env": want["env"], "memory_mb": memory,
                         "git_host": gh.url if getattr(gh, "source", "github") == "gitlab" else None}}, timeout=30)
            deadline = time.monotonic() + BUILD_TIMEOUT
            while time.monotonic() < deadline:
                r = self.cluster._call(server, "GET", f"/api/cluster/copies/{hid}/releases/{started['release_id']}")
                if r["status"] in ("live", "failed", "superseded"):
                    error = None if r["status"] == "live" else str(r.get("error") or r["status"])
                    break
                time.sleep(self.poll)
        except Exception as exc:  # noqa: BLE001 - GitHub, the network, an answer that makes no sense: shown, tried again
            error = str(exc) or type(exc).__name__
        finally:
            revoke()
        self._note(want, server, "failed" if error else "live", time.time(), error)
        note = f"{app['id']}: helper on {server['name']}: {error or 'live at ' + live['sha'][:7]}"
        self.db.audit("cluster", "helper", error is None, service_id=app["id"], detail=note[:500])
        notes.append(note)

    # -- the dashboard and MCP --------------------------------------------------------------

    def status(self, app: dict) -> dict:
        value = self.state(app["id"])
        declared, seen = value.get("declared") or {}, value.get("servers") or {}
        return {"declared": bool(declared.get("helper")), "enabled": not value.get("off"),
                "memory_mb": (declared.get("helper") or {}).get("memory_mb"), "needs_domain": not app.get("domain"),
                "servers": [{"id": s["id"], "name": s["name"],
                             **({k: seen[str(s["id"])].get(k) for k in ("status", "error", "sha", "at")}
                                if str(s["id"]) in seen and not value.get("off")
                                else {"status": "off" if value.get("off") else "waiting",
                                      "error": None, "sha": None, "at": None})}
                            for s in self.db.list_cluster_servers()]}

    def turn(self, app: dict, on: bool, actor: str) -> dict:
        def save(value: dict) -> None:
            value.pop("servers", None)  # asked by hand: a helper that failed is tried again now
            if on:
                value.pop("off", None)
            else:
                value["off"] = True
        self._change(app["id"], save)
        self.db.audit(actor, "app-helpers", True, service_id=app["id"], detail="on" if on else "off")
        self.kick()
        return self.status(app)
