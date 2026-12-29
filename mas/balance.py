"""Which apps can run on several servers at once, where, and with which share of the visits.

Fixed rules, no AI. Every app gets a verdict, with its reasons:

- ``ok``: nothing found that two copies would break;
- ``review``: it may work, a person decides (files written, sessions in memory, timers, payments);
- ``keep``: one server only (its data is there, a bot that would answer twice, nothing to share).

Only ``ok`` apps are spread from here, so an API token (Claude) may ask for it: it never overrides a verdict. The
variables of an app travel with its copy, so an app that has some only goes to a server a person allowed to take
over ("Can take over"), which holds every secret already.

The code of the app is read as text, never executed. A pattern it misses is caught by the deploy: a copy that does
not answer is left out of the load balancer.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import threading
import time

from mas.cluster import ClusterError
from mas.clustermaint import MAIN, ClusterMaintenance
from mas.deploy import PROXY_TYPES, WEIGHTS_SETTING, app_paths, app_resources
from mas.models import ServiceType

OK, REVIEW, KEEP = "ok", "review", "keep"
MAX_FILES = 3000
MAX_FILE = 512 * 1024
MAX_TOTAL = 24 * 1024 * 1024
MAX_WEIGHT = 10
BUSY = 0.8              # load per core above which a server gets no more copies
COPY_MB = 256           # memory counted for a copy without a limit of its own
FOLLOW_EVERY = 300      # seconds between two looks at the load of the servers
FOLLOW_STEP = 0.10      # nginx is only reloaded when the share of a server moves by this much of all the visits
SPARE_MB = 512          # left free on the server that receives it (builds, the system)

SKIP_DIRS = {"node_modules", ".git", ".next", ".venv", "venv", "__pycache__", "dist", "build", ".output", "coverage",
             "test", "tests", "__tests__", "e2e", "docs", "public", "static"}
JS = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx")

BOTS = {"discord.js", "@discordjs/core", "eris", "oceanic.js", "telegraf", "grammy", "node-telegram-bot-api",
        "@slack/bolt", "whatsapp-web.js", "@whiskeysockets/baileys", "tmi.js", "mineflayer", "discord-py", "discord",
        "py-cord", "nextcord", "disnake", "python-telegram-bot", "aiogram", "pytelegrambotapi", "twitchio"}
STORES = {"sqlite3", "better-sqlite3", "lowdb", "nedb", "@seald-io/nedb", "node-json-db", "@electric-sql/pglite",
          "tinydb"}
TIMERS = {"node-cron", "cron", "node-schedule", "bree", "agenda", "apscheduler", "schedule", "celery"}
MEMORY = {"socket.io", "ws", "express-session", "@modelcontextprotocol/sdk", "mcp", "fastmcp", "flask-socketio",
          "python-socketio"}
UPLOADS = {"multer", "formidable"}
PAYMENTS = {"stripe", "@paypal/checkout-server-sdk", "@paypal/paypal-server-sdk", "@mollie/api-client",
            "mollie-api-python", "@lemonsqueezy/lemonsqueezy.js", "square", "paypalrestsdk"}
DEPENDENCY_RULES = (
    (BOTS, KEEP, "a bot: two copies would answer every message twice"),
    (STORES, KEEP, "keeps its data in a file of this server"),
    (PAYMENTS, REVIEW, "takes payments: a person decides"),
    (TIMERS, REVIEW, "runs timed tasks: each copy would run them"),
    (MEMORY, REVIEW, "keeps sessions or connections in memory: a visitor may land on the other copy"),
    (UPLOADS, REVIEW, "receives files: they would stay on the server that got them"),
)

LOOPBACK_JS = re.compile(r"\.listen\(([^;\n]{0,200}?['\"`](?:127\.0\.0\.1|localhost|::1)['\"`])")
LOOPBACK_PY = re.compile(r"\bhost\s*=\s*['\"](?:127\.0\.0\.1|localhost)['\"]")
LOOPBACK_CMD = re.compile(r"(?:^|[\s=])(?:127\.0\.0\.1|localhost)(?::|\s|$)")
SQLITE = re.compile(r"['\"]node:sqlite['\"]|^\s*(?:import|from)\s+(?:sqlite3|aiosqlite)\b|sqlite(?:\+aiosqlite)?:///", re.M)
WRITES_JS = re.compile(r"\b(?:writeFile|writeFileSync|appendFile|appendFileSync|createWriteStream)\s*\(")
WRITES_PY = re.compile(r"\bopen\([^)\n]*,\s*(?:mode\s*=\s*)?['\"][wax]b?\+?['\"]|\.write_(?:text|bytes)\(")
SOURCE_RULES = (
    (JS, LOOPBACK_JS, KEEP, "only listens on 127.0.0.1, so no other server reaches a copy: listen on the HOST variable"),
    ((".py",), LOOPBACK_PY, KEEP,
     "only listens on 127.0.0.1, so no other server reaches a copy: listen on the HOST variable"),
    ((*JS, ".py"), SQLITE, KEEP, "keeps its data in a file of this server (SQLite)"),
    (JS, WRITES_JS, REVIEW, "writes files on its server"),
    ((".py",), WRITES_PY, REVIEW, "writes files on its server"),
)
UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._/@\[\]-]+")


def _python_deps(requirements: str, pyproject: str) -> set[str]:
    names = re.findall(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirements, re.M)
    block = re.search(r"^dependencies\s*=\s*\[(.*?)^\s*\]", pyproject, re.M | re.S)
    if block:
        names += re.findall(r"['\"]\s*([A-Za-z0-9][A-Za-z0-9._-]*)", block.group(1))
    return {re.sub(r"[-_.]+", "-", n).lower() for n in names}


def _node_deps(text: str) -> set[str]:
    try:
        deps = json.loads(text or "{}").get("dependencies")
    except (ValueError, AttributeError):
        return set()
    return {str(k).lower() for k in deps} if isinstance(deps, dict) else set()


def _read(path: str) -> str:
    """A regular file of the repository, never through a link (its author chose where links go)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        return fh.read(MAX_FILE).decode("utf-8", "replace")


def inspect_source(folder: str, python: bool | None = None) -> list[tuple[str, str]]:
    """(verdict, reason) for everything found in the code of an app. ``folder``: a real path. ``python``: whether the
    app runs on Python or Node.js; the scripts of the other language are tools beside it (None: read both)."""
    code = (*JS, ".py") if python is None else (".py",) if python else JS
    found: dict[str, tuple[str, str]] = {}
    deps: set[str] = set()
    files = size = 0
    for here, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(names):
            path = os.path.join(here, name)
            top = here == folder
            if top and name == "package.json":
                deps |= _node_deps(_read(path))
            elif top and name == "requirements.txt":
                deps |= _python_deps(_read(path), "")
            elif top and name == "pyproject.toml":
                deps |= _python_deps("", _read(path))
            if not name.endswith(code) or re.search(r"\.(?:test|spec|config|d)\.[a-z]+$", name):
                continue
            files += 1
            text = _read(path)
            size += len(text)
            if files > MAX_FILES or size > MAX_TOTAL:
                found["size"] = (REVIEW, "too much code to check by itself")
                break
            shown = UNSAFE_NAME.sub("_", os.path.relpath(path, folder))[:120]
            for suffixes, pattern, verdict, reason in SOURCE_RULES:
                if reason in found or not name.endswith(suffixes):
                    continue
                hit = pattern.search(text)
                if hit and "HOST" in hit.group(0):  # listen(port, process.env.HOST || '127.0.0.1')
                    continue
                if hit:
                    found[reason] = (verdict, f"{reason} ({shown})")
        if "size" in found:
            break
    for names_, verdict, reason in DEPENDENCY_RULES:
        hits = sorted(deps & names_)
        if hits:
            found[reason] = (verdict, f"{reason} ({', '.join(hits[:3])})")
    return list(found.values())


def shares(free: dict[str, float]) -> dict[str, int]:
    """Small whole weights in proportion to the free cores of each server."""
    if not free:
        return {}
    most = max(free.values())
    weights = {k: max(1, round(MAX_WEIGHT * v / most)) if most > 0 else 1 for k, v in free.items()}
    divisor = math.gcd(*weights.values())
    return {k: v // divisor for k, v in weights.items()}


def moved(old: dict[str, int], new: dict[str, int]) -> bool:
    """Whether the visits would really go elsewhere: small changes are not worth a reload of nginx."""
    if old.keys() != new.keys():
        return True
    before, after = sum(old.values()), sum(new.values())
    return any(abs(old[k] / before - new[k] / after) >= FOLLOW_STEP for k in new)


class Balancer:
    def __init__(self, cluster) -> None:
        self.cluster, self.db, self.deployer = cluster, cluster.db, cluster.deployer
        self.upkeep = ClusterMaintenance(cluster)
        self.lock = threading.Lock()
        self.followed: float | None = None

    # -- one app ---------------------------------------------------------------------------------------

    def assess(self, app: dict) -> dict:
        reasons: list[tuple[str, str]] = []
        live = self.db.get_release(app["current_release"]) if app["current_release"] else None
        if app["mode"] != "managed" or app.get("replica_of") or ServiceType(app["type"]) not in PROXY_TYPES:
            reasons.append((KEEP, "served by the main server itself (only Node.js, Next.js and Python apps have copies)"))
        elif not live or not live.get("sha"):
            reasons.append((KEEP, "no version online yet"))
        else:
            if not app.get("domain"):
                reasons.append((KEEP, "no domain, so no visits to share: a second copy would do its work twice"))
            local = self.cluster.local_data(app)
            if local:
                reasons.append((KEEP, f"its data is on this server ({', '.join(local[:3])})"))
            if LOOPBACK_CMD.search(app.get("start_command") or ""):
                reasons.append((KEEP, "its start command only listens on 127.0.0.1, so no other server reaches a copy: "
                                      "use $HOST there"))
            folder = self._code(app)
            if folder is None:
                reasons.append((REVIEW, "its code could not be read"))
            else:
                reasons += inspect_source(folder, ServiceType(app["type"]) == ServiceType.PYTHON)
        verdicts = {v for v, _ in reasons}
        verdict = KEEP if KEEP in verdicts else REVIEW if REVIEW in verdicts else OK
        reasons.sort(key=lambda r: r[0] != KEEP)
        return {"verdict": verdict, "reasons": list(dict.fromkeys(text for _, text in reasons))}

    def _code(self, app: dict) -> str | None:
        host, paths = self.cluster.host, app_paths(self.cluster.config, app["id"])
        release = host.readlink(paths.current)
        # only a folder of its own releases: never elsewhere on the server
        if not release or os.path.dirname(os.path.normpath(release)) != paths.releases:
            return None
        root = os.path.realpath(host.real(release))
        folder = os.path.realpath(os.path.join(root, (app.get("root_dir") or "").strip("/")))
        inside = folder == root or folder.startswith(root + os.sep)
        return folder if inside and os.path.isdir(folder) else None

    # -- the whole cluster -----------------------------------------------------------------------------

    def _refuse_if_driven(self) -> None:
        if self.cluster.driven_by() or self.cluster.superseded():
            raise ClusterError("another server leads this cluster: ask that one")

    def plan(self, copies: int = 1) -> dict:
        """Verdict of every app and what would change. Changes nothing."""
        self._refuse_if_driven()
        nodes = self.upkeep._look()
        address = {s["id"]: s["address"] for s in self.db.list_cluster_servers()}
        busy = {i: (n["load"] or 0) / n["cpus"] if n["cpus"] else 1.0 for i, n in nodes.items()}
        room = {i: (n["free_mb"] or 0) - SPARE_MB for i, n in nodes.items()}
        usable = {i for i, n in nodes.items() if i != MAIN and n["up"] and not n["paused"] and address.get(i)}
        visits = self._visits(nodes)
        apps = []
        for app in self.db.list_apps():
            chosen = [i for i in json.loads(app.get("cluster") or "[]") if i in nodes]
            backends = [b.rsplit(":", 1)[0].strip("[]") for b in json.loads(app.get("cluster_backends") or "[]")]
            serving = [i for i in chosen if address.get(i) in backends]
            entry = {"id": app["id"], "domain": app.get("domain"), **self.assess(app),
                     "servers": [nodes[MAIN]["name"], *(nodes[i]["name"] for i in serving)],
                     "copy_not_answering": [nodes[i]["name"] for i in chosen if i not in serving], "add": []}
            if serving:
                entry["visits_15min"] = visits.get(app["id"], {})
            missing = copies - len(chosen)
            if entry["verdict"] == OK and missing > 0:
                need = app_resources(app).get("memory_mb") or COPY_MB
                able = [i for i in usable - set(chosen) if busy[i] < BUSY and room[i] >= need]
                if any(r["status"] in ("queued", "building") for r in self.db.list_releases(app["id"], 5)):
                    able = []
                    entry["blocked"] = "a deployment is running: try again once it is done"
                if app.get("env"):
                    trusted = [i for i in able if self.cluster.is_standby(i)]
                    if able and not trusted:
                        entry["blocked"] = ("it has variables (secrets), and no available server is allowed to take over: "
                                            "a person ticks \"Can take over\" on the Servers page, or chooses the "
                                            "servers on the app's Load balancing card")
                    able = trusted
                able.sort(key=lambda i: (-room[i], busy[i], i))
                for i in able[:missing]:
                    room[i] -= need
                    entry["add"].append(i)
                if not entry["add"] and "blocked" not in entry:
                    entry["blocked"] = "no other server is available, or none has enough free memory or CPU"
            apps.append(entry)
        weights = self._shares_now(nodes, address)
        servers = [{"id": i, "name": n["name"], "up": n["up"], "in_maintenance": n["paused"], "cpus": n["cpus"],
                    "load": n["load"], "free_mb": n["free_mb"],
                    "weight": weights.get("self" if i == MAIN else address.get(i) or "")} for i, n in nodes.items()]
        return {"servers": servers, "weights": weights, "apps": apps}

    @staticmethod
    def _shares_now(nodes: dict[int, dict], address: dict[int, str]) -> dict[str, int]:
        """The share of each server that takes visits, from its free cores right now."""
        return shares({("self" if i == MAIN else address[i]): max(n["cpus"] - (n["load"] or 0), n["cpus"] * 0.1)
                       for i, n in nodes.items()
                       if n["cpus"] and (i == MAIN or (n["up"] and not n["paused"] and address.get(i)))})

    def _visits(self, nodes: dict[int, dict]) -> dict[str, dict[str, int]]:
        """Requests each server really answered in the last 15 minutes, per app (from the logs of nginx)."""
        found: dict[str, dict[str, int]] = {}
        for app in self.cluster.traffic()["apps"]:
            counts = found.setdefault(app["id"], {})
            for b in app["backends"]:
                name = nodes[MAIN]["name"] if b["server"] == "self" else \
                    nodes[b["server"]]["name"] if b["server"] in nodes else b["address"]
                counts[name] = counts.get(name, 0) + b["requests_15min"]
        return found

    def follow(self, now: float | None = None) -> list[str]:
        """Called by the background loop: the shares follow the load of the servers. Only once apps were spread
        from here (shares chosen by nobody stay equal), and nginx alone is touched: no app is deployed or restarted.
        Returns the apps whose shares changed."""
        now = time.monotonic() if now is None else now
        if self.followed is not None and now - self.followed < FOLLOW_EVERY:
            return []
        try:
            old = json.loads(self.db.get_setting(WEIGHTS_SETTING) or "{}")
        except ValueError:
            return []
        if not isinstance(old, dict) or not old or any(type(w) is not int or w < 1 for w in old.values()) \
                or self.cluster.driven_by() or self.cluster.superseded():
            return []
        spread = [a for a in self.db.list_apps() if json.loads(a.get("cluster_backends") or "[]")]
        if not spread or not self.lock.acquire(blocking=False):
            return []
        try:
            self.followed = now
            address = {s["id"]: s["address"] for s in self.db.list_cluster_servers()}
            new = self._shares_now(self.upkeep._look(), address)
            if "self" not in new:
                return []
            # a silent or resting server keeps its share compared to this one: nginx or the maintenance leaves it out
            absent = set(old) & (set(address.values()) - set(new))
            if absent and "self" in old:
                new = shares({**new, **{h: new["self"] * old[h] / old["self"] for h in absent}})
            if not moved(old, new):
                return []
            self.db.set_setting(WEIGHTS_SETTING, json.dumps(new))
            changed, failed = [], []
            for app in spread:
                if any(r["status"] in ("queued", "building") for r in self.db.list_releases(app["id"], 5)):
                    continue  # its deploy writes the new shares
                try:
                    if self.deployer.refresh_vhost(app["id"]):
                        changed.append(app["id"])
                except Exception as exc:  # noqa: BLE001 - nginx refused: the previous site is back, the others go on
                    failed.append(f"{app['id']}: {exc}")
            detail = ", ".join(f"{'this server' if k == 'self' else k} {w}" for k, w in new.items())
            self.db.audit("cluster", "balance-shares", not failed, detail="; ".join([detail, *failed])[:500])
            return changed
        finally:
            self.lock.release()

    def apply(self, wanted: list[str] | None, copies: int, actor: str) -> dict:
        """Spread the ``ok`` apps (all of them, or ``wanted``), each redeployed at the version already online."""
        if not self.lock.acquire(blocking=False):
            raise ClusterError("the apps are already being spread")
        try:
            plan = self.plan(copies)
            known = {a["id"] for a in plan["apps"]}
            unknown = sorted(set(wanted or []) - known)
            if unknown:
                raise ClusterError(f"unknown apps: {', '.join(unknown)}")
            names = {s["id"]: s["name"] for s in plan["servers"]}
            started, left = [], []
            todo = [a for a in plan["apps"] if wanted is None or a["id"] in wanted]
            if any(a["add"] for a in todo):
                self.db.set_setting(WEIGHTS_SETTING, json.dumps(plan["weights"]))
            for entry in todo:
                if not entry["add"]:
                    why = entry["reasons"] if entry["verdict"] != OK else [entry.get("blocked") or "already spread"]
                    left.append({"id": entry["id"], "verdict": entry["verdict"], "why": why})
                    continue
                app = self.db.get_app(entry["id"])
                self.cluster.set_app_servers(app, [*json.loads(app.get("cluster") or "[]"), *entry["add"]])
                started.append({"id": entry["id"], "to": [names[i] for i in entry["add"]],
                                "release_id": self._redeploy(app)})
                self.db.audit(actor, "app-balance", True, service_id=app["id"],
                              detail=f"copies on {', '.join(names[i] for i in entry['add'])}")
            return {"started": started, "left_alone": left, "weights": plan["weights"]}
        finally:
            self.lock.release()

    def stop(self, app_id: str, actor: str) -> dict:
        """Back to the main server only."""
        self._refuse_if_driven()
        app = self.db.get_app(app_id)
        if app is None:
            raise ClusterError(f"unknown apps: {app_id}")
        if not json.loads(app.get("cluster") or "[]"):
            return {"notes": ["it runs on the main server only already"], "release_id": None}
        notes = self.cluster.set_app_servers(app, [])
        self.db.audit(actor, "app-balance", True, service_id=app_id, detail="main server only")
        return {"notes": notes, "release_id": self._redeploy(app)}

    def _redeploy(self, app: dict) -> int | None:
        """The version online, not the head of the branch: spreading an app must not publish new code."""
        live = self.db.get_release(app["current_release"]) if app["current_release"] else None
        return self.deployer.enqueue(app["id"], "failover", "cluster", sha=live["sha"]) if live and live.get("sha") else None
