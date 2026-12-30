"""Several Mas servers working together: one drives, the others run copies of its apps.

Joining: server B creates a join token (shown once, stored as its SHA-256, which is also the key that
signs the calls: whoever reads B's mas.db can drive B, as whoever reads its secret.key could); server A
adds B with its dashboard URL and that token. A token lets its holder deploy code on the server: it is as sensitive as a root
password, and travels only over HTTPS.

Load balancing: an app of A can run on servers of the cluster too. When A deploys it, every chosen
server receives the same commit, a short-lived clone token from A's GitHub App and the app's settings;
it builds its copy, which listens on its private address (the network between the servers: a VPC, a
WireGuard or Tailscale network — never a public address). A adds the copies that answer to the nginx
upstream of the app; a server that fails is left out until the next deploy.
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from cryptography.fernet import InvalidToken

from mas import __version__, clusterseal
from mas.config import Config, save_section
from mas.db import Database
from mas.deploy import (DOMAIN_RE, PROXY_TYPES, DeployError, Deployer, ReleaseLog, allocate_port, app_instances,
                        validate_app, validate_commands)
from mas.dns import load_providers, save_providers, server_ips
from mas.envcrypt import ENV_KEY_RE, decrypt_env, encrypt_env, load_fernet
from mas.host import Host
from mas.models import ServiceType

log = logging.getLogger(__name__)

TOKEN_PREFIX = "masc_"
EPOCH_SETTING = "cluster_epoch"
MAX_EPOCH_LEAP = 10  # promotions a server may have missed while it was off
PRIMARY_SETTING = "cluster_primary"
STATE_SETTING = "cluster_state"
PROMOTED_SETTING = "cluster_promoted_deploys"
ADDRESS_SETTING = "cluster_address"
NAME_SETTING = "cluster_name"
# Networks the copies may listen on: private ranges, CGNAT (Tailscale), IPv6 ULA.
PRIVATE_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                                   "100.64.0.0/10", "fc00::/7")]
BUILD_TIMEOUT = 1800
WINDOW_SHORT, WINDOW_LONG = 60, 900  # seconds: requests of the last minute / quarter of an hour
UPSTREAM_TAIL = 8 * 1024 * 1024      # read the end of the upstream log only
TRAFFIC_CACHE_S = 3                  # several open pages share one reading
SEALED_TOKENS = "cluster_sealed_tokens"  # driven server: join tokens (hashes) seen in a sealed call
SEALED_PEERS = "cluster_sealed_peers"    # primary: server URLs that answered sealed (never a bearer again)
STANDBY_SETTING = "cluster_standby"  # JSON list of the server ids that receive the state (absent: all)
MAINTENANCE_SETTING = "cluster_maintenance"  # JSON {server id: {"since", "by"}} (mas.clustermaint)
AUTO_SETTING = "cluster_auto_takeover"       # "1": the servers that receive the state take over by themselves
VIP_SETTING = "cluster_vip"                  # virtual address the main server holds (mas.vip)
WAITING_SETTING = "cluster_waiting"          # JSON {app id: [server ids]}: silent servers that get their copy back
SUPERSEDED_SETTING = "cluster_superseded"    # JSON {"by", "at"}: another server took this one's place
FORMER_TOKENS = "cluster_former_tokens"      # tokens dropped at a promotion: they only open "you were replaced"
FORMER_SETTING = "cluster_former"            # JSON {"address", "apps"}: the main server this one replaced
DRIVEN_FOR = 600                             # seconds since the last call of a main server
FAILOVER_AFTER = 120                 # seconds a server may be silent before its copies move elsewhere


class ClusterError(Exception):
    pass


RETIRE_PREFIX = "cluster:retire:"  # + a new token's hash -> the id of the token it replaces


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def validate_address(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        raise ClusterError(f"{address!r} is not an IP address") from None
    if not any(ip in net for net in PRIVATE_NETS):
        raise ClusterError(f"{ip} is not a private address: the copies of the apps would be reachable from the "
                           "internet. Use the address of the private network between the servers (VPC, WireGuard, "
                           "Tailscale…)")
    return str(ip)


def validate_url(url: str) -> str:
    """https://… (another Mas with its dashboard), or http://<private address>:<port> (an agent, reached
    over the private network: VPC, WireGuard, Tailscale)."""
    url = url.strip().rstrip("/")
    if " " in url or len(url) > 300:
        raise ClusterError("invalid address")
    if url.startswith("https://"):
        return url
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == "http" and parsed.hostname and not parsed.path:
        try:
            validate_address(parsed.hostname)
            return url
        except ClusterError:
            pass
    raise ClusterError("use https://… (a Mas with its dashboard) or http://<private address>:7070 (an agent)")


Opener = Callable[[str, str, dict, bytes | None, float], tuple[int, Any]]


USERNAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,31}$")  # as mas.auth
ROLES = ("admin", "editor", "author", "viewer")  # as mas.db
LINE_RE = re.compile(r"^[^\x00-\x1f\x7f]{0,500}$")


def check_state(state: Any) -> dict:
    """The state a primary sends, checked like the same data typed in the dashboard: it becomes apps, units,
    nginx sites and accounts on promotion, and a primary that was taken over sends what it wants."""
    def fail(what: str):
        raise ClusterError(f"invalid state: {what}")

    def line(value, what, optional=True):
        if value is None and optional:
            return
        if not isinstance(value, str) or not LINE_RE.fullmatch(value):
            fail(what)

    if not isinstance(state, dict) or not isinstance(state.get("apps", []), list):
        fail("not an object")
    if state.get("cleared"):
        return state
    epoch = state.get("epoch", 1)
    if not isinstance(epoch, int) or isinstance(epoch, bool) or not 1 <= epoch < 2 ** 31:
        fail("epoch")
    primary = state.get("primary") or {}
    if not isinstance(primary, dict):
        fail("primary")
    line(primary.get("name"), "primary name")
    if primary.get("address") is not None:
        try:
            validate_address(primary["address"])
        except (ClusterError, TypeError, AttributeError):
            fail("primary address")
    for srv in state.get("servers") or []:
        if not isinstance(srv, dict):
            fail("server")
        line(srv.get("name"), "server name", optional=False)
        line(srv.get("token"), "server token")
        if srv.get("token") is not None and not srv["token"].startswith(TOKEN_PREFIX):
            fail("server token")
        try:
            validate_url(srv.get("url"))
            if srv.get("address") is not None:
                validate_address(srv["address"])
        except (ClusterError, TypeError, AttributeError):
            fail(f"server {srv.get('name')}")
    for a in state.get("apps") or []:
        if not isinstance(a, dict) or not all(isinstance(a.get(k), str) for k in ("id", "name", "repo", "branch",
                                                                                     "type")):
            fail("app")
        try:
            validate_app(a["id"], a["repo"], a["branch"], a.get("domain"), a["type"])
            validate_commands(a.get("build_command"), a.get("start_command"), a.get("root_dir"))
        except (DeployError, TypeError) as exc:
            fail(f"app {a['id']}: {exc}")
        line(a["name"], f"app {a['id']} name")
        aliases = a.get("aliases") or []
        if not isinstance(aliases, list) or not all(isinstance(d, str) and DOMAIN_RE.fullmatch(d) for d in aliases):
            fail(f"app {a['id']} aliases")
        env = a.get("env") or {}
        if not isinstance(env, dict) or not all(isinstance(k, str) and ENV_KEY_RE.fullmatch(k) and isinstance(v, str)
                                                and "\n" not in v and "\r" not in v for k, v in env.items()):
            fail(f"app {a['id']} variables")
        if not isinstance(a.get("cluster") or [], list):
            fail(f"app {a['id']} servers")
    for u in state.get("users") or []:
        if not isinstance(u, dict) or not isinstance(u.get("username"), str) \
                or not USERNAME_RE.fullmatch(u["username"]) or u.get("role", "admin") not in ROLES:
            fail("account")
        line(u.get("password_hash"), "account password", optional=False)
        line(u.get("totp_secret"), "account two-factor secret")
    gh = state.get("github")
    if gh is not None:
        if not isinstance(gh, dict) or not isinstance(gh.get("app_id"), int) \
                or not isinstance(gh.get("private_key"), str) or "PRIVATE KEY" not in gh["private_key"] \
                or len(gh["private_key"]) > 20_000:
            fail("GitHub App")
        line(gh.get("app_slug"), "GitHub App name")
        line(gh.get("webhook_secret"), "GitHub webhook secret")
    check_state_extras(state, fail, line)
    email = state.get("letsencrypt_email")
    line(email, "Let's Encrypt e-mail")
    if email is not None and "@" not in email:
        fail("Let's Encrypt e-mail")
    return state


def check_state_extras(state: dict, fail: Callable, line: Callable) -> None:
    """The keys an automatic takeover needs (absent from the state of an older Mas)."""
    from mas.dnsproviders import PROVIDERS
    from mas.jobs import JobError, check_job

    for a in state.get("apps") or []:
        jobs, local = a.get("jobs") or [], a.get("local_data") or []
        if not isinstance(jobs, list) or len(jobs) > 100 or not isinstance(local, list) \
                or not all(isinstance(x, str) for x in local):
            fail(f"app {a['id']} jobs")
        try:
            a["jobs"] = [check_job(j) for j in jobs]
        except (JobError, TypeError, ValueError, KeyError) as exc:
            fail(f"app {a['id']} jobs: {exc}")
    takeover = state.get("takeover")
    if takeover is not None and (not isinstance(takeover, dict) or not isinstance(takeover.get("auto"), bool)
                                 or type(takeover.get("rank")) is not int or not 0 <= takeover["rank"] < 1000):
        fail("takeover")
    if state.get("vip") is not None:
        try:
            validate_address(state["vip"])
        except (ClusterError, AttributeError):
            fail("virtual address")
    public = state.get("public") or []
    if not isinstance(public, list) or len(public) > 2:
        fail("public addresses")
    for ip in public:
        if ip is not None:
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                fail("public addresses")
    dns = state.get("dns") or {}
    if not isinstance(dns, dict):
        fail("DNS accounts")
    for kind, entry in dns.items():
        if kind not in PROVIDERS or not isinstance(entry, dict) or not isinstance(entry.get("creds"), dict) \
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in entry["creds"].items()):
            fail("DNS accounts")
        line(entry.get("account"), "DNS account name")


# A database or a cache on this very server, named in a variable of the app.
LOCAL_URL_RE = re.compile(r"^(?:postgres(?:ql)?|mysql|mariadb|mongodb|redis|rediss|amqp)(?:\+[a-z0-9]+)?://"
                          r"(?:[^@/\s]*@)?(?:localhost|127\.\d+\.\d+\.\d+|\[::1\]|host\.docker\.internal)(?=[:/?]|$)", re.I)
LOCAL_HOST_RE = re.compile(r"^(?:localhost|127\.\d+\.\d+\.\d+|::1)(?::\d+)?$", re.I)
DATA_KEY_RE = re.compile(r"(?:^|_)(?:DB|DATABASE|PG|PGHOST|POSTGRES|MYSQL|MARIADB|MONGO|REDIS)(?:_|$)", re.I)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A peer never redirects: urllib would send the join token (Authorization) to the new address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise urllib.error.HTTPError(req.full_url, code, f"redirect to {newurl} refused", headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirect)
MAX_ANSWER = 32 * 1024 * 1024


def peer_address(value: Any) -> str:
    """The private address a peer says it has: checked like one typed here (it ends up in nginx)."""
    if not isinstance(value, str):
        raise ClusterError("the server answered an invalid address")
    return validate_address(value)


def peer_ports(value: Any) -> list[int]:
    """Ports a peer says its copy listens on: integers only (they end up in nginx)."""
    if not isinstance(value, list) or len(value) > 16 or not all(
            type(p) is int and 1 <= p <= 65535 for p in value):
        raise ClusterError("the server answered invalid ports")
    return value


def _urllib_opener(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> tuple[int, Any]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_ANSWER + 1)
            if len(raw) > MAX_ANSWER:  # a peer taken over must not fill this server's memory
                raise ClusterError("the server sent a larger answer than Mas accepts")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read(1_000_000) or b"{}").get("detail")
        except ValueError:
            detail = None
        return exc.code, {"detail": detail or exc.reason}


# Fixes another server may be asked to apply from the primary's Servers page: those an API token may apply too
# (api_deploy.health_fix). Deleting a certificate, restarting every site, cleaning the disk or opening the firewall
# stays with a person at that server's own dashboard.
REMOTE_FIX_EXCLUDED = ("disk-cleanup", "firewall-open-ports")


def remote_fix_allowed(action: str) -> bool:
    from mas.healthfix import ACTIONS
    spec = ACTIONS.get(action)
    return spec is not None and not spec.get("danger") and action not in REMOTE_FIX_EXCLUDED


class Cluster:
    def __init__(self, host: Host, config: Config, db: Database, deployer: Deployer,
                 opener: Opener = _urllib_opener) -> None:
        self.host, self.config, self.db, self.deployer = host, config, db, deployer
        self.opener = opener
        deployer.spread = self.spread
        self.on_watch: list[Callable[[], None]] = []  # called at every look at the servers (mas.helpers)
        self._tails: dict[str, dict] = {}
        self.down_since: dict[int, float] = {}  # server id → monotonic time it stopped answering
        self._pushed: dict[int, str] = {}  # server id → digest of the last state it received
        self.state_sent: dict[int, float] = {}  # server id → when it last received the state
        self._traffic_cache: tuple[float, dict] | None = None
        self._health: dict | None = None  # the last health summary of this server (see health_summary)
        self._health_lock = threading.Lock()
        self.run_checks: Callable[[], list] | None = None  # replaced in tests
        self.heard = time.monotonic()  # last call of the main server (or the start of Mas: silence counts from there)
        self._heard_one = False
        self.announce: Callable[[str, str], Any] | None = None  # tell the administrators (mas.hostalerts)

    # -- this server -------------------------------------------------------------

    def name(self) -> str:
        return self.db.get_setting(NAME_SETTING) or socket.gethostname()

    def address(self) -> str | None:
        return self.db.get_setting(ADDRESS_SETTING)

    def configure(self, name: str | None, address: str | None) -> None:
        if name is not None:
            self.db.set_setting(NAME_SETTING, name.strip()[:60] or None)
        if address is not None:
            self.db.set_setting(ADDRESS_SETTING, validate_address(address) if address.strip() else None)

    def info(self) -> dict:
        """What the other servers see of this one (also shown on the Servers page)."""
        mem = {}
        for line in (self.host.read_text("/proc/meminfo") or "").splitlines():
            key, _, rest = line.partition(":")
            if rest.split() and rest.split()[0].isdigit():
                mem[key] = int(rest.split()[0]) // 1024
        load = (self.host.read_text("/proc/loadavg") or "0 0 0").split()[:3]
        uptime = (self.host.read_text("/proc/uptime") or "0").split()[0]
        try:
            disk = shutil.disk_usage(self.host.real("/"))
            disk_info = {"total_gb": round(disk.total / 1e9, 1), "free_gb": round(disk.free / 1e9, 1)}
        except OSError:
            disk_info = None
        apps = []
        for a in self.db.list_apps():
            live = self.db.get_release(a["current_release"]) if a["current_release"] else None
            apps.append({"id": a["id"], "name": a["name"], "type": a["type"], "domain": a["domain"],
                         "replica_of": a.get("replica_of"), "sha": (live or {}).get("sha"),
                         "status": (self.db.list_releases(a["id"], 1) or [{}])[0].get("status")})
        return {"name": self.name(), "version": __version__, "sha": self.source_sha(), "address": self.address(), "role": self.config.cluster_role,
                "cpus": os.cpu_count(), "load": [float(x) for x in load],
                "memory": {"total_mb": mem.get("MemTotal"), "available_mb": mem.get("MemAvailable")},
                "disk": disk_info, "uptime_s": int(float(uptime)), "apps": apps, "gitlab": self._gitlab(),
                "health": self.health_summary()}

    def source_sha(self) -> str | None:
        """The commit of Mas installed here (None: not from a git checkout)."""
        from mas.selfupdate import local_head
        head = local_head(Path(self.config.src_dir))
        return head[1] if head else None

    HEALTH_TTL = 600  # the checks read the whole server: once every ten minutes at most, in the background

    def health_summary(self) -> dict | None:
        """The health checks of this server, counted (errors, warnings) with the titles of the errors, for the Servers
        page of the primary. The last summary is returned at once (None before the first one); a stale one is
        refreshed in the background, so a probe never waits for the checks."""
        current = self._health
        if (current is None or time.time() - current["checked_at"] > self.HEALTH_TTL) and self._health_lock.acquire(
                blocking=False):
            threading.Thread(target=self._refresh_health, daemon=True, name="cluster-health").start()
        return current

    def _refresh_health(self) -> None:
        try:
            if self.run_checks is not None:
                checks = self.run_checks()
            else:
                from mas.health import run_checks
                checks = run_checks(self.host, self.config, dns=False, db=self.db)
            from mas.healthfix import ACTIONS
            errors = [c.title for c in checks if c.level == "error"]
            fixes = [{"title": c.title, "action": c.action, "target": c.target, "label": ACTIONS[c.action]["label"]}
                     for c in checks if c.level in ("error", "warning") and c.action and c.target
                     and remote_fix_allowed(c.action)]
            self._health = {"checked_at": time.time(), "errors": len(errors),
                            "warnings": sum(1 for c in checks if c.level == "warning"), "titles": errors[:5],
                            "fixes": fixes[:10]}
        except Exception:  # noqa: BLE001 - the probe goes on without a summary
            log.exception("health summary failed")
        finally:
            self._health_lock.release()

    def fix_here(self, action: str, target: str, actor: str) -> dict:
        """A fix of this server's health page, asked by the primary (Servers page): only the ones an API token may
        apply too, and only while the problem is still found here (HealthFixer checks it again)."""
        if not remote_fix_allowed(action):
            raise ClusterError("this fix is applied from the server's own dashboard")
        from mas.healthfix import FixError, HealthFixer

        def redeploy(app_ids: list[str]) -> str:
            for app_id in app_ids:
                with contextlib.suppress(DeployError):
                    self.deployer.enqueue(app_id, "manual", "health")
            return "Deploying again: " + ", ".join(app_ids)

        fixer = HealthFixer(self.host, self.config, Path(self.db.path).parent / "backups", redeploy, self.db)
        try:
            result = fixer.apply(action, target)
        except FixError as exc:
            self.db.audit(actor, f"fix-{action}", False, detail=f"{target}: {exc}"[:500])
            raise ClusterError(str(exc)) from None
        self.db.audit(actor, f"fix-{action}", result["ok"], detail=target)
        if self._health is not None:
            self._health = {**self._health, "checked_at": 0}  # looked at again at the next probe
        return {"ok": bool(result.get("ok")), "output": str(result.get("output") or "")[-4000:]}

    def fix_on(self, server_id: int, action: str, target: str) -> dict:
        """Ask another server to apply one of the fixes its health summary offers."""
        server = next((x for x in self.db.list_cluster_servers() if x["id"] == server_id), None)
        if server is None:
            raise ClusterError("unknown server")
        if not remote_fix_allowed(action):
            raise ClusterError("this fix is applied from the server's own dashboard")
        answer = self._call(server, "POST", "/api/cluster/fix", {"action": action, "target": target}, timeout=180)
        if not isinstance(answer, dict):
            raise ClusterError(f"{server['name']}: an answer that is not an object")
        return {"ok": answer.get("ok") is True, "output": str(answer.get("output") or "")[-4000:]}

    # -- where this server stands ------------------------------------------------------

    def _json(self, key: str, default: Any) -> Any:
        try:
            value = json.loads(self.db.get_setting(key) or "null")
        except ValueError:
            return default
        return value if isinstance(value, type(default)) else default

    def heard_ago(self) -> int | None:
        """Seconds since the main server last called this one (None: not since Mas started)."""
        return round(time.monotonic() - self.heard) if self._heard_one else None

    def driven_by(self) -> str | None:
        """The name of the main server that drives this one, while it does."""
        name = self.db.get_setting(PRIMARY_SETTING)
        if not name:
            return None
        for token in self.db.list_cluster_tokens():
            try:
                used = datetime.fromisoformat(token["last_used"] or "")
            except ValueError:
                continue
            used = used if used.tzinfo else used.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - used).total_seconds() < DRIVEN_FOR:
                return name
        return None

    def superseded(self) -> dict | None:
        """Set when another server took this one's place: it must not act as the main one anymore."""
        return self._json(SUPERSEDED_SETTING, {}) or None

    def set_superseded(self, by: str) -> None:
        if self.superseded() is None:
            self.db.set_setting(SUPERSEDED_SETTING, json.dumps({"by": by[:60], "at": round(time.time())}))
            self.db.audit("cluster", "superseded", True, detail=by[:60])
            if self.announce is not None:
                with contextlib.suppress(Exception):
                    self.announce(f"{by[:60]} took over from this server",
                                  f"{by[:60]} is the main server now. Add this server back from its Servers page.")

    def in_maintenance(self) -> dict[int, dict]:
        return {int(k): v for k, v in self._json(MAINTENANCE_SETTING, {}).items()
                if k.isdigit() and isinstance(v, dict)}

    def address_known(self, address: str) -> bool:
        return address == self.address() or any(s["address"] == address for s in self.db.list_cluster_servers())

    def forget_servers(self) -> None:
        """A replaced main server becomes a server like the others: it drives none anymore."""
        for app in self.db.list_apps():
            if app.get("cluster") or app.get("cluster_backends"):
                self.db.update_app(app["id"], cluster=None, cluster_backends=None)
        for server in self.db.list_cluster_servers():
            self.db.delete_cluster_server(server["id"])
        for key in (MAINTENANCE_SETTING, WAITING_SETTING, FORMER_SETTING):
            self.db.set_setting(key, None)

    def signing_hash(self, prefix: str) -> str | None:
        """The token of a signed call: a valid one, or one dropped when this server took over (it opens nothing but
        the answer "you were replaced", which only a holder of that token can read and trust)."""
        found = self.db.cluster_token_hash(prefix)
        if found is None and prefix:
            former = [h for h in self._set(FORMER_TOKENS) if h.startswith(prefix)]
            found = former[0] if len(former) == 1 else None
        return found

    def is_former_token(self, token_hash: str | None) -> bool:
        return bool(token_hash) and token_hash in self._set(FORMER_TOKENS)

    def local_data(self, app: dict) -> list[str]:
        """Why an app cannot simply run elsewhere: what it keeps on this server only."""
        out = [f"folder {d}" for d in self.deployer.persistent_dirs(app["id"])]
        try:
            env = decrypt_env(self._fernet(), app["env"]) if app.get("env") else {}
        except Exception:  # noqa: BLE001 - unreadable variables: nothing to say about them
            env = {}
        out += [f"variable {k}" for k, v in sorted(env.items())
                if LOCAL_URL_RE.match(v.strip()) or (DATA_KEY_RE.search(k) and LOCAL_HOST_RE.match(v.strip()))]
        return out

    # -- the firewall, for the other servers only ---------------------------------------

    def _open_ports(self, rules: list[tuple[str, str, str]]) -> list[str]:
        """``rules``: (source address or network, port or first:last, protocol)."""
        from mas.platform import _firewall
        firewall = _firewall(self.host)
        notes, reload = [], False
        for source, ports, proto in rules:
            if firewall == "ufw":  # writes /etc/ufw, which mas.service cannot: through systemd-run
                argv = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "ufw", "allow", "proto", proto,
                        "from", source, "to", "any", "port", ports]
            elif firewall == "firewalld":
                reload = True
                argv = ["firewall-cmd", "--permanent", f'--add-rich-rule=rule family="ipv4" source address="{source}" '
                        f'port port="{ports.replace(":", "-")}" protocol="{proto}" accept']
            elif firewall:
                notes.append(f"{firewall}: let {source} reach {proto} {ports.replace(':', '-')} if it blocks it")
                continue
            else:
                return []
            res = self.host.run(argv, timeout=60)
            notes.append(f"{firewall}: {proto} {ports.replace(':', '-')} open to {source}" if res and res.ok else
                         f"{firewall}: could not open {proto} {ports.replace(':', '-')} to {source}")
        if reload:
            self.host.run(["firewall-cmd", "--reload"], timeout=60)
        return notes

    def allow_from(self, address: str) -> list[str]:
        """Let the main server reach the calls and the copies of the apps on this one: its address only."""
        try:
            ip = ipaddress.ip_address(validate_address(address))
        except ClusterError:
            return []
        if ip.version != 4:
            return []
        return self._open_ports([(str(ip), str(self.config.port), "tcp"),
                                 (str(ip), f"{self.config.port_min}:{self.config.port_max}", "tcp")])

    def open_to_network(self) -> list[str]:
        """Let the servers of the private networks find this one (`mas cluster open`)."""
        from mas.lan import UDP_PORT, interfaces
        rules = []
        for net in dict.fromkeys(str(i["network"]) for i in interfaces(self.host)):
            rules += [(net, str(self.config.port), "tcp"), (net, str(UDP_PORT), "udp")]
        return self._open_ports(rules)

    def _gitlab(self) -> list[dict]:
        """A GitLab running on this server, for the primary's GitLab settings (see mas.gitlab.detect)."""
        try:
            from mas.gitlab import detect
            return detect(self.host)
        except Exception:  # noqa: BLE001 - never break the probe
            return []

    # -- join tokens (this server is driven) -------------------------------------------

    def create_token(self, name: str) -> str:
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        self.db.create_cluster_token(name.strip()[:60] or "cluster", hash_token(token))
        return token

    def check_sealed(self, token_hash: str | None) -> dict | None:
        """The join token that signed a sealed call (checked by mas.clusterseal). The first call signed with a
        token made by rotate_token retires the token it replaces."""
        if not token_hash:
            return None
        found = self.db.use_cluster_token(token_hash)
        if found is not None and token_hash not in self._set(SEALED_TOKENS):
            self._add(SEALED_TOKENS, token_hash)
        if found is not None:
            retire = self.db.get_setting(RETIRE_PREFIX + token_hash)
            if retire:
                for token in self.db.list_cluster_tokens():
                    if str(token["id"]) == retire and token["id"] != found["id"]:
                        self.db.delete_cluster_token(token["id"])
                self.db.set_setting(RETIRE_PREFIX + token_hash, "")
        return found

    def rotate_token(self, used: dict) -> str:
        """A new join token for the primary that called with ``used``; ``used`` stops working at the first call
        signed with the new one (a lost answer leaves the old one working). After a promotion the former primary
        still holds the old one: the new primary rotates them all so it alone drives the servers."""
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        new_hash = hash_token(token)
        self.db.create_cluster_token(str(used.get("name") or "cluster"), new_hash)
        self.db.set_setting(RETIRE_PREFIX + new_hash, str(used["id"]))
        return token

    def rotate_tokens(self) -> list[str]:
        """Swap the join token of every server this one drives for a new one. Returns what could not be done."""
        notes = []
        fernet = self._fernet()
        for server in self.db.list_cluster_servers():
            try:
                answer = self._call(server, "POST", "/api/cluster/tokens/rotate", {})
                token = answer.get("token") if isinstance(answer, dict) else None
                if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
                    raise ClusterError(f"{server['name']}: no new token in the answer")
                self.db.update_cluster_server(server["id"], token=encrypt_env(fernet, {"token": token}))
                server = {**server, "token": encrypt_env(fernet, {"token": token})}
                self._call(server, "GET", "/api/cluster/self", timeout=10)  # retires the old token there
            except ClusterError as exc:
                notes.append(f"{exc}: its join token was not replaced (the former primary may still drive it; "
                             "run `sudo mas agent rotate-tokens` once it answers)")
        return notes

    def _set(self, key: str) -> set[str]:
        try:
            raw = json.loads(self.db.get_setting(key) or "[]")
        except ValueError:
            return set()
        return {x for x in raw if isinstance(x, str)} if isinstance(raw, list) else set()

    def _add(self, key: str, value: str) -> None:
        self.db.set_setting(key, json.dumps(sorted(self._set(key) | {value})))

    # -- the other servers (this server drives) ----------------------------------------

    def _fernet(self):
        return load_fernet(self.host, self.config.secret_key_path)

    def _call(self, server: dict, method: str, path: str, body: dict | None = None, timeout: float = 15) -> Any:
        token = decrypt_env(self._fernet(), server["token"]).get("token", "")
        token_hash, primary = hash_token(token), f"{self.epoch()}:{self.name()}"
        authorization, data = clusterseal.seal_request(token_hash, method, path, primary, body)
        headers = {"Authorization": authorization, "Accept": "application/json", "X-Mas-Primary": primary}
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            status, payload = self.opener(method, f"{server['url']}{path}", headers, data, timeout)
            if status == 401 and isinstance(payload, dict) and payload.get("detail") == "invalid cluster token" \
                    and server["url"] not in self._set(SEALED_PEERS):
                # the join token is never sent in clear: a Mas before sealed calls must be updated first
                raise ClusterError(f"{server['name']}: refused the signed call (update Mas on that server, or "
                                   "create a new join token there)")
            if status < 500 and clusterseal.is_sealed(payload):
                payload = clusterseal.open_payload(token_hash, payload, clusterseal.nonce_of(authorization))
                if server["url"] not in self._set(SEALED_PEERS):
                    self._add(SEALED_PEERS, server["url"])
                detail = payload.get("detail") if isinstance(payload, dict) else None
                if status == 401 and isinstance(detail, dict) and isinstance(detail.get("superseded_by"), str):
                    # only a server that was given the state may say it took over
                    by = "".join(c for c in detail["superseded_by"] if c.isprintable())[:60] or server["name"]
                    if server.get("id") is not None and self.is_standby(server["id"]):
                        self.set_superseded(by)
                    raise ClusterError(f"{by} took over: it is the main server now")
            elif status < 400:
                # a Mas that accepted the signed call seals its answer: a plain one comes from someone on the way
                # (an address, ports or "live" made up to send an app's visitors elsewhere)
                raise ClusterError(f"{server['name']}: an answer that is not sealed was refused")
        except (OSError, ValueError) as exc:
            raise ClusterError(f"{server['name']}: unreachable ({getattr(exc, 'reason', exc)})") from None
        if status >= 400:
            detail = payload.get("detail") if isinstance(payload, dict) else None
            raise ClusterError(f"{server['name']}: {detail or f'HTTP {status}'}")
        return payload

    def self_info(self, server: dict, timeout: float = 6) -> dict:
        """What another server says about itself, with the shapes this server relies on checked: a server that
        was taken over answers what it wants, and must not break the overview or the failover of the others."""
        info = self._call(server, "GET", "/api/cluster/self", timeout=timeout)
        if not isinstance(info, dict):
            raise ClusterError(f"{server['name']}: an answer that is not an object")
        def text(value, limit=120):  # shown on the Servers page and written to the logs
            if not isinstance(value, str):
                return None
            return "".join(c for c in value if c.isprintable())[:limit] or None

        def number(value):
            return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        out: dict = {"name": text(info.get("name"), 60), "version": text(info.get("version"), 40),
                     "sha": text(info.get("sha"), 64),
                     "role": text(info.get("role"), 20), "cpus": number(info.get("cpus")),
                     "uptime_s": number(info.get("uptime_s")),
                     "address": info["address"] if isinstance(info.get("address"), str) else None}
        load = info.get("load")
        out["load"] = [x for x in load[:3] if number(x) is not None] if isinstance(load, list) else []
        memory, disk = info.get("memory"), info.get("disk")
        out["memory"] = {k: v for k, v in memory.items() if k in ("total_mb", "available_mb") and number(v) is not None} \
            if isinstance(memory, dict) else {}
        out["disk"] = {k: v for k, v in disk.items() if k in ("total_gb", "free_gb") and number(v) is not None} \
            if isinstance(disk, dict) else None
        apps = info.get("apps")
        out["apps"] = [{"id": a["id"][:60], "name": text(a.get("name"), 60), "type": text(a.get("type"), 20),
                        "domain": text(a.get("domain"), 253), "replica_of": text(a.get("replica_of"), 60),
                        "sha": text(a.get("sha"), 64), "status": text(a.get("status"), 20)}
                       for a in apps[:500] if isinstance(a, dict) and isinstance(a.get("id"), str)] \
            if isinstance(apps, list) else []
        found = info.get("gitlab")
        out["gitlab"] = [{"kind": text(g.get("kind"), 20), "name": text(g.get("name"), 60),
                          "image": text(g.get("image"), 200), "version": text(g.get("version"), 40),
                          "url": g["url"][:300] if isinstance(g.get("url"), str)
                          and re.fullmatch(r"https?://[^\s<>\"'\\]+", g["url"]) else None}
                         for g in found[:10] if isinstance(g, dict)] if isinstance(found, list) else []
        health = info.get("health")
        if isinstance(health, dict) and number(health.get("errors")) is not None:
            titles, fixes = health.get("titles"), health.get("fixes")
            out["health"] = {
                "checked_at": number(health.get("checked_at")) or 0, "errors": int(health["errors"]),
                "warnings": int(number(health.get("warnings")) or 0),
                "titles": [t for t in (text(x, 200) for x in titles[:5]) if t] if isinstance(titles, list) else [],
                # only the fixes this server would ask for anyway (the agent checks again)
                "fixes": [{"title": text(f.get("title"), 200), "action": f["action"], "target": f["target"][:200],
                           "label": text(f.get("label"), 80)}
                          for f in fixes[:10] if isinstance(f, dict) and isinstance(f.get("action"), str)
                          and remote_fix_allowed(f["action"]) and isinstance(f.get("target"), str)]
                if isinstance(fixes, list) else []}
        elif "health" in info:  # not checked yet; an older Mas sends no summary at all (no line on the page)
            out["health"] = None
        return out

    def add_server(self, url: str, token: str) -> dict:
        url = validate_url(url)
        if any(s["url"] == url for s in self.db.list_cluster_servers()):
            raise ClusterError("this server is already in the cluster")
        sealed = encrypt_env(self._fernet(), {"token": token.strip()})
        probe = {"name": url, "url": url, "token": sealed}
        info = self.self_info(probe)
        if not isinstance(info.get("name"), (str, type(None))):
            info["name"] = None
        if not info.get("address"):
            raise ClusterError(f"{url} has no private address yet: set it on its Servers page")
        info["address"] = peer_address(info["address"])
        if info["address"] == self.address():
            raise ClusterError("that is this server")
        sid = self.db.add_cluster_server(info.get("name") or url, url, sealed, info["address"])
        self.learn_address(info["address"])
        self.welcome_former(sid, info["address"])
        return {"id": sid, "name": info.get("name"), "address": info["address"]}

    def learn_address(self, toward: str) -> None:
        """This server's own address on the network of another one, when nobody chose it: without it the other server
        cannot tell whether this one is still alive, and never takes over."""
        if self.address():
            return
        from mas.lan import interfaces  # mas.lan imports this module
        with contextlib.suppress(OSError, ValueError):
            family = socket.AF_INET6 if ":" in toward else socket.AF_INET
            with socket.socket(family, socket.SOCK_DGRAM) as sock:  # nothing is sent: the kernel names the route
                sock.connect((toward, 9))
                source = sock.getsockname()[0]
            if source in {i["address"] for i in interfaces(self.host)}:
                self.db.set_setting(ADDRESS_SETTING, source)

    def welcome_former(self, server_id: int, address: str | None, deploy: bool = True) -> None:
        """The main server this one replaced is back as a server like the others: the apps both ran run on both
        again."""
        former = self._json(FORMER_SETTING, {})
        if not address or former.get("address") != address:
            return
        self.db.set_setting(FORMER_SETTING, None)
        for app_id in former.get("apps") or []:
            app = self.db.get_app(app_id)
            if app is None or app.get("replica_of"):
                continue
            chosen = set(json.loads(app.get("cluster") or "[]")) | {server_id}
            self.db.update_app(app_id, cluster=json.dumps(sorted(chosen)))
            if deploy:
                self.redeploy_live(app_id)

    def redeploy_live(self, app_id: str) -> None:
        """Deploy again the version that is live (never a newer commit nobody asked for)."""
        app = self.db.get_app(app_id)
        live = self.db.get_release(app["current_release"]) if app and app["current_release"] else None
        if live and live.get("sha"):
            with contextlib.suppress(DeployError):
                self.deployer.enqueue(app_id, "failover", "cluster", sha=live["sha"])

    def spread_all(self, server_id: int) -> list[str]:
        """Run every app that can on a new server too (mas.balance decides). Returns what was left out, and why."""
        from mas.balance import OK, Balancer
        balancer, notes = Balancer(self), []
        for app in self.db.list_apps():
            if app["mode"] != "managed" or app.get("replica_of") or not app["current_release"]:
                continue
            if ServiceType(app["type"]) not in PROXY_TYPES:
                continue  # static and PHP sites are served by the main server; relayed if it goes down
            found = balancer.assess(app)
            if found["verdict"] != OK:
                notes.append(f"{app['name']}: stays on this server only: {'; '.join(found['reasons'][:3])}")
                continue
            chosen = set(json.loads(app.get("cluster") or "[]")) | {server_id}
            self.db.update_app(app["id"], cluster=json.dumps(sorted(chosen)))
            self.redeploy_live(app["id"])
            notes.append(f"{app['name']}: a copy is being built there")
        return notes

    def remove_server(self, server_id: int) -> list[str]:
        """Leave a server: its copies are removed there, and from the apps here."""
        server = self.db.get_cluster_server(server_id)
        if server is None:
            raise ClusterError("unknown server")
        notes = []
        for app in self.db.list_apps():
            chosen = json.loads(app.get("cluster") or "[]")
            if server_id in chosen:
                try:
                    self._call(server, "DELETE", f"/api/cluster/copies/{app['id']}")
                except ClusterError as exc:
                    notes.append(f"{app['id']}: {exc}")
                self.db.update_app(app["id"], cluster=json.dumps([s for s in chosen if s != server_id]) or None)
                notes.append(f"{app['id']}: no copy on {server['name']} anymore (redeploy to update nginx)")
        self.db.delete_cluster_server(server_id)
        resting = {str(k): v for k, v in self.in_maintenance().items() if k != server_id}
        self.db.set_setting(MAINTENANCE_SETTING, json.dumps(resting) if resting else None)
        drained = {app: {k: v for k, v in servers.items() if k != str(server_id)}
                   for app, servers in self._json("cluster_drained", {}).items() if isinstance(servers, dict)}
        drained = {app: servers for app, servers in drained.items() if servers}
        self.db.set_setting("cluster_drained", json.dumps(drained) if drained else None)
        return notes

    def overview(self, record: bool = True) -> dict:
        """``record``: a server that says its address changed is written down (an administrator's look; a
        read-only one only shows it)."""
        servers = self.db.list_cluster_servers()
        resting = self.in_maintenance()

        def probe(server: dict) -> dict:
            down = self.down_since.get(server["id"])
            out = {"id": server["id"], "name": server["name"], "url": server["url"], "address": server["address"],
                   "info": None, "error": None, "latency_ms": None,
                   "down_for_s": round(time.monotonic() - down) if down is not None else None,
                   "state_sent_at": self.state_sent.get(server["id"]), "standby": self.is_standby(server["id"]),
                   "maintenance": resting.get(server["id"]),
                   "can_lead": self.is_standby(server["id"]) and server["id"] in self.state_sent}
            started = time.monotonic()
            try:
                out["info"] = self.self_info(server, timeout=6)
                out["latency_ms"] = round((time.monotonic() - started) * 1000)
                if record and out["info"].get("address") and out["info"]["address"] != server["address"]:
                    moved = peer_address(out["info"]["address"])
                    taken = {self.address()} | {s["address"] for s in servers if s["id"] != server["id"]}
                    if moved in taken:  # its copies' traffic would go to this server or another one
                        raise ClusterError(f"{server['name']} says its address is {moved}, the address of another "
                                           "server: kept the known one, check that server")
                    self.db.update_cluster_server(server["id"], address=moved)
                    self.db.audit("cluster", "server-address", True, detail=f"{server['name']}: {server['address']} "
                                  f"→ {moved}")
                    out["info"]["address"] = out["address"] = moved
            except ClusterError as exc:
                out["error"] = str(exc)
            return out

        with ThreadPoolExecutor(max_workers=8) as pool:
            peers = list(pool.map(probe, servers))
        return {"self": self.info(), "servers": peers, "tokens": self.db.list_cluster_tokens()}

    # -- taking over when the primary is gone (promotion) --------------------------------
    # The primary sends every server its state: apps and their settings, the servers and their join tokens,
    # its GitHub App and the dashboard accounts. A server keeps it encrypted with its own key, and
    # `mas agent promote` makes it the primary from that state. The epoch (+1 at each promotion) travels
    # with every call: a server refuses an older primary, so the former one cannot take back control.

    def epoch(self) -> int:
        try:
            return int(self.db.get_setting(EPOCH_SETTING) or 1)
        except ValueError:
            return 1

    def accept_primary(self, header: str | None) -> None:
        """On a driven server: refuse calls from a primary older than the latest one seen. The header is signed
        with the call (mas.clusterseal), it is required, and the epoch may not leap ahead: a single bad call
        must not lock the real primary out with a huge epoch."""
        epoch_text, _, name = (header or "").partition(":")
        name = "".join(c for c in name if c.isprintable()).strip()[:60]
        try:
            epoch = int(epoch_text)
        except ValueError:
            epoch = 0
        if epoch < 1 or not name:
            raise ClusterError("a call without the primary's epoch: update Mas on the primary server")
        seen = self.epoch()
        if epoch < seen:
            raise ClusterError(f"{name} is not the primary anymore (a newer primary took over): "
                               "remove the servers from its Servers page or promote it again")
        if epoch > seen + MAX_EPOCH_LEAP:
            raise ClusterError(f"{name} claims epoch {epoch} while this server knows {seen}: refused")
        if epoch > seen:
            self.db.set_setting(EPOCH_SETTING, str(epoch))
        self.db.set_setting(PRIMARY_SETTING, name)
        self.heard, self._heard_one = time.monotonic(), True

    def state(self) -> dict:
        fernet = self._fernet()
        servers = self.db.list_cluster_servers()
        urls = {s["id"]: s["url"] for s in servers}
        apps = []
        for a in self.db.list_apps():
            if a["mode"] != "managed" or a.get("replica_of"):
                continue  # adopted folders and ready-made services live on this server only
            apps.append({k: a.get(k) for k in ("id", "name", "repo", "branch", "type", "domain", "root_dir",
                                               "build_command", "start_command", "auto_deploy")}
                        | {"aliases": json.loads(a.get("aliases") or "[]"), "env": decrypt_env(fernet, a["env"]),
                           "jobs": self._json(f"jobs:{a['id']}", []), "local_data": self.local_data(a),
                           "cluster": [urls[i] for i in json.loads(a.get("cluster") or "[]") if i in urls]})
        github = None
        pem = self.host.read_text(self.config.github_private_key_path) if self.config.github_app_id else None
        if pem:
            github = {"app_id": self.config.github_app_id, "app_slug": self.config.github_app_slug,
                      "webhook_secret": self.config.github_webhook_secret, "private_key": pem}
        return {"epoch": self.epoch(), "primary": {"name": self.name(), "address": self.address()},
                "servers": [{"name": s["name"], "url": s["url"], "address": s["address"],
                             "token": decrypt_env(fernet, s["token"]).get("token")} for s in servers],
                "apps": apps, "github": github,
                "users": [{"username": u["username"], "password_hash": u["password_hash"],
                           "totp_secret": u["totp_secret"], "role": u["role"]} for u in self.db.list_users()],
                "public": list(server_ips(self.db, self.config)), "vip": self.db.get_setting(VIP_SETTING),
                "dns": load_providers(self.host, self.config, self.db),
                "letsencrypt_email": self.config.letsencrypt_email}

    # The state holds every secret: only the servers an administrator trusts to take over receive it. Until a
    # choice is made every server does (the behaviour before the choice existed).
    def standby_ids(self) -> set[int] | None:
        try:
            raw = json.loads(self.db.get_setting(STANDBY_SETTING) or "null")
        except ValueError:
            return None
        return {i for i in raw if isinstance(i, int)} if isinstance(raw, list) else None

    def auto_takeover(self) -> bool:
        return self.db.get_setting(AUTO_SETTING) == "1"

    def takeover_ready(self) -> dict:
        """On the main server: would another one take over by itself? (mas.takeover decides there.)"""
        servers = self.db.list_cluster_servers()
        ready = [s["name"] for s in servers if self.is_standby(s["id"]) and s["id"] in self.state_sent
                 and s["id"] not in self.down_since]
        reason = ("no other server yet" if not servers else "automatic takeover is off" if not self.auto_takeover()
                  else "this server has no private address: set it on this page" if not self.address()
                  else f"{ready[0]} is ready to take over" if ready
                  else "no server has received the state of this one yet")
        return {"armed": bool(self.auto_takeover() and ready and self.address()), "reason": reason}

    def set_auto_takeover(self, auto: bool) -> None:
        self.db.set_setting(AUTO_SETTING, "1" if auto else None)

    def is_standby(self, server_id: int) -> bool:
        chosen = self.standby_ids()
        return chosen is None or server_id in chosen

    def set_standby(self, server_id: int, standby: bool) -> None:
        servers = self.db.list_cluster_servers()
        if not any(s["id"] == server_id for s in servers):
            raise ClusterError("unknown server")
        chosen = self.standby_ids()
        chosen = {s["id"] for s in servers} if chosen is None else chosen
        chosen = chosen | {server_id} if standby else chosen - {server_id}
        self.db.set_setting(STANDBY_SETTING, json.dumps(sorted(chosen)))
        self._pushed.pop(server_id, None)
        if not standby:  # what it received before is erased there
            server = next(s for s in servers if s["id"] == server_id)
            self._call(server, "PUT", "/api/cluster/state", {"apps": [], "cleared": True}, timeout=20)
            self.state_sent.pop(server_id, None)

    def _push_state(self, servers: dict[int, dict]) -> None:
        servers = {i: s for i, s in servers.items() if self.is_standby(i)}
        if not servers:
            return
        state = self.state()
        auto = self.auto_takeover()
        ranks = [s["id"] for s in self.db.list_cluster_servers() if self.is_standby(s["id"])]  # who goes first
        for server in servers.values():
            # a server does not need its own join token: a copy that leaks gives one fewer key
            own = {**state, "takeover": {"auto": auto, "rank": ranks.index(server["id"])}, "servers": [p for p in state["servers"] if p["url"] != server["url"]]}
            digest = hashlib.sha256(json.dumps(own, sort_keys=True).encode()).hexdigest()
            if self._pushed.get(server["id"]) == digest:
                continue
            try:
                self._call(server, "PUT", "/api/cluster/state", own, timeout=20)
                self._pushed[server["id"]] = digest
                self.state_sent[server["id"]] = time.time()
            except ClusterError as exc:
                log.warning("cluster state not sent: %s", exc)

    def store_state(self, state: dict) -> None:
        """On a driven server: keep the state of the primary, encrypted, for a promotion."""
        if state.get("cleared"):  # the primary no longer trusts this server to take over
            self.db.set_setting(STATE_SETTING, None)
            return
        check_state(state)
        self.db.set_setting(STATE_SETTING, self._fernet().encrypt(json.dumps(state).encode()).decode())

    def stored_state(self) -> dict | None:
        raw = self.db.get_setting(STATE_SETTING)
        if not raw:
            return None
        try:
            return json.loads(self._fernet().decrypt(raw.encode()))
        except (InvalidToken, ValueError):
            return None

    def promote(self, force: bool = False, probe: Callable[[str], bool] | None = None,
                auto: bool = False) -> dict:
        """Make this server the primary, from the last state the former primary sent. Returns what was
        done and what is left to the person (DNS, dashboard). ``auto``: nobody is watching, so the apps whose data
        lives on the former primary are held back: started here they would come up empty, and take new data the
        two servers could never reconcile."""
        state = self.stored_state()
        if state is None:
            raise ClusterError("no state received from a primary yet: this server cannot take over")
        check_state(state)  # kept by an older Mas that did not check it on receipt
        old = state.get("primary") or {}
        if not force and old.get("address") and (probe or _answers)(old["address"]):
            raise ClusterError(f"{old.get('name')} ({old['address']}) still answers: promote with --force only if "
                               "it is really out of service")
        fernet = self._fernet()
        notes: list[str] = []
        # 1. accounts of the dashboard, GitHub App
        for u in state.get("users") or []:
            if not self.db.get_user(u["username"]):
                uid = self.db.create_user(u["username"], u["password_hash"], u.get("role") or "admin")
                if u.get("totp_secret"):
                    # a code typed on the old primary in the last minute must not work once more here
                    self.db.update_user(uid, totp_secret=u["totp_secret"], totp_last_step=int(time.time() // 30) + 1)
        gh = state.get("github")
        if gh:
            before = self.host.read_text(self.config.github_private_key_path)
            if before and before != gh["private_key"]:  # this server had its own GitHub App
                kept = self.config.github_private_key_path + ".before-takeover"
                self.host.write_text(kept, before, mode=0o600)
                notes.append(f"the GitHub App of the former primary replaces the one of this server (key kept: {kept})")
            self.host.write_text(self.config.github_private_key_path, gh["private_key"], mode=0o600)
            save_section(self.host, "github", {"app_id": gh["app_id"], "app_slug": gh.get("app_slug"),
                                               "private_key_path": self.config.github_private_key_path,
                                               "webhook_secret": gh.get("webhook_secret")})
        else:
            notes.append("no GitHub App in the state: connect one in Settings → GitHub")
        if state.get("letsencrypt_email"):
            save_section(self.host, "deploy", {"letsencrypt_email": state["letsencrypt_email"]})
        if state.get("dns"):
            mine_dns = load_providers(self.host, self.config, self.db)
            save_providers(self.host, self.config, self.db, {**state["dns"], **mine_dns})
        self.db.set_setting(VIP_SETTING, state.get("vip"))
        self.db.set_setting(AUTO_SETTING, "1" if (state.get("takeover") or {}).get("auto") else None)
        # 2. the other servers (not this one, not the former primary)
        mine = self.address()
        for s in state.get("servers") or []:
            if s.get("address") in (mine, old.get("address")) or not s.get("token"):
                continue
            if not any(x["url"] == s["url"] for x in self.db.list_cluster_servers()):
                self.db.add_cluster_server(s["name"], s["url"], encrypt_env(fernet, {"token": s["token"]}),
                                           s.get("address"))
        ids = {s["url"]: s["id"] for s in self.db.list_cluster_servers()}
        # 3. the apps: a copy running here becomes the app itself; the others are created
        deploy, held, both = [], [], []
        returning = self.superseded() is not None  # this server was the primary before: its apps are the same ones
        for a in state.get("apps") or []:
            if auto and a.get("local_data"):
                held.append(a["id"])
                notes.append(f"{a['id']}: not started here, its data is on {old.get('name')} "
                             f"({', '.join(a['local_data'][:3])})")
                continue
            if a.get("cluster"):
                both.append(a["id"])
            if a.get("jobs"):
                self.db.set_setting(f"jobs:{a['id']}", json.dumps(a["jobs"]))
            fields = {"name": a["name"], "repo": a["repo"], "branch": a["branch"], "type": a["type"],
                      "domain": a.get("domain"), "root_dir": a.get("root_dir") or "",
                      "build_command": a.get("build_command"), "start_command": a.get("start_command"),
                      "auto_deploy": int(a.get("auto_deploy") or 0), "installation_id": None,
                      "env": encrypt_env(fernet, a["env"]) if a.get("env") else None,
                      "aliases": json.dumps(a["aliases"]) if a.get("aliases") else None,
                      "cluster": json.dumps(sorted(ids[u] for u in a.get("cluster") or [] if u in ids)) or None,
                      "replica_of": None, "bind": None, "cluster_backends": None}
            if fields["cluster"] == "[]":
                fields["cluster"] = None
            existing = self.db.get_app(a["id"])
            if existing and not existing.get("replica_of") and not returning:
                notes.append(f"{a['id']}: an app of this server has the same id, kept as it is")
                continue
            if existing:
                self.db.update_app(a["id"], **fields)
            else:
                port = allocate_port(self.host, self.config, self.db) if ServiceType(a["type"]) in PROXY_TYPES \
                    else None
                self.db.create_app(a["id"], mode="managed", port=port, **fields)
            deploy.append(a["id"])
        self.db.set_setting(EPOCH_SETTING, str(int(state.get("epoch") or 1) + 1))
        self.db.set_setting(PROMOTED_SETTING, json.dumps(deploy))  # deployed when mas restarts as the primary
        save_section(self.host, "cluster", {"role": "primary", "address": mine})
        # The former primary holds this server's join tokens and those of every other server: a primary nobody
        # drives keeps none, and the others get new ones only this server knows.
        # Its calls get "you were replaced" in return, so that it steps aside when it comes back.
        self.db.set_setting(FORMER_TOKENS, json.dumps(self.db.cluster_token_hashes()))
        for token in self.db.list_cluster_tokens():
            self.db.delete_cluster_token(token["id"])
        self.db.set_setting(FORMER_SETTING, json.dumps({"address": old.get("address"), "apps": both}))
        for key in (PRIMARY_SETTING, SUPERSEDED_SETTING, STATE_SETTING):
            self.db.set_setting(key, None)
        notes += self.rotate_tokens()
        domains = sorted({d for a in state.get("apps") or [] for d in [a.get("domain"), *(a.get("aliases") or [])]
                          if d})
        return {"former_primary": old.get("name"), "apps": deploy, "domains": domains, "notes": notes,
                "held": held, "epoch": self.epoch()}

    # -- keeping the copies up (auto-fill) ----------------------------------------------

    def watch(self, now: float | None = None) -> list[str]:
        """Probe the servers; when one that runs copies has not answered for FAILOVER_AFTER seconds,
        move its copies to an available server (the one with the most free memory) and redeploy the
        app, so the load balancer gets its capacity back. Called by the background loop of the primary."""
        now = now or time.monotonic()
        servers = self.db.list_cluster_servers()
        if not servers or self.superseded():
            return []
        healthy: dict[int, dict] = {}

        def probe(server: dict) -> tuple[dict, dict | None]:
            try:
                return server, self.self_info(server, timeout=5)
            except ClusterError:
                return server, None

        with ThreadPoolExecutor(max_workers=8) as pool:
            for server, info in pool.map(probe, servers):
                if info is None:
                    self.down_since.setdefault(server["id"], now)
                else:
                    if self.down_since.pop(server["id"], None) is not None:
                        self.db.audit("cluster", "server-back", True, detail=server["name"])
                    healthy[server["id"]] = info
        self._push_state({sid: next(s for s in servers if s["id"] == sid) for sid in healthy})
        notes = []
        if self.superseded():  # one of them just said so: it drives them now
            return notes
        for hook in self.on_watch:
            hook()
        resting = self.in_maintenance()
        notes += self._give_back_copies(healthy, resting)
        apps = self.db.list_apps()
        # a server that came back may still run a copy that was moved elsewhere meanwhile: remove it
        for sid, info in healthy.items():
            server = next(s for s in servers if s["id"] == sid)
            for copy in info.get("apps") or []:
                owner = next((a for a in apps if a["id"] == copy["id"]), None)
                if copy.get("replica_of") == self.name() and owner is not None \
                        and sid not in json.loads(owner.get("cluster") or "[]"):
                    try:
                        self._call(server, "DELETE", f"/api/cluster/copies/{copy['id']}")
                        notes.append(f"{copy['id']}: old copy removed from {server['name']}")
                    except ClusterError as exc:
                        notes.append(str(exc))
        for app in apps:
            chosen = json.loads(app.get("cluster") or "[]")
            dead = [sid for sid in chosen if now - self.down_since.get(sid, now) >= FAILOVER_AFTER
                    and sid not in resting]
            if not dead:
                continue
            spare = sorted((sid for sid in healthy if sid not in chosen and sid not in resting),
                           key=lambda sid: -(healthy[sid].get("memory", {}).get("available_mb") or 0))
            names = {s["id"]: s["name"] for s in servers}
            new = [sid for sid in chosen if sid not in dead] + spare[:len(dead)]
            moved = ", ".join(f"{names[d]} → {names[n]}" for d, n in zip(dead, spare))
            note = f"{app['id']}: {', '.join(names[d] for d in dead)} down" + \
                (f", copy moved ({moved})" if spare else ", no other server available: left out of the load balancer")
            self.db.update_app(app["id"], cluster=json.dumps(sorted(new)) if new else None)
            lost = dead[len(spare):]
            if lost:  # nobody replaced them: they get their copy back when they answer again
                waiting = self._json(WAITING_SETTING, {})
                waiting[app["id"]] = sorted(set(waiting.get(app["id"]) or []) | set(lost))
                self.db.set_setting(WAITING_SETTING, json.dumps(waiting))
            self.db.audit("cluster", "failover", bool(spare), service_id=app["id"], detail=note)
            self.deployer.enqueue(app["id"], "failover", "cluster")
            notes.append(note)
        return notes

    def _give_back_copies(self, healthy: dict[int, dict], resting: dict[int, dict]) -> list[str]:
        """A server that was silent and that nobody replaced answers again: its apps run on it again."""
        waiting, notes = self._json(WAITING_SETTING, {}), []
        if not waiting:
            return notes
        known = {s["id"]: s["name"] for s in self.db.list_cluster_servers()}
        left: dict[str, list[int]] = {}
        for app_id, ids in waiting.items():
            app = self.db.get_app(app_id)
            if app is None or not isinstance(ids, list):
                continue
            back = [i for i in ids if i in healthy and i not in resting]
            rest = [i for i in ids if i in known and i not in back]
            if rest:
                left[app_id] = rest
            if back:
                chosen = set(json.loads(app.get("cluster") or "[]")) | set(back)
                self.db.update_app(app_id, cluster=json.dumps(sorted(chosen)))
                note = f"{app_id}: back on {', '.join(known[i] for i in back)}"
                self.db.audit("cluster", "failback", True, service_id=app_id, detail=note)
                self.redeploy_live(app_id)
                notes.append(note)
        self.db.set_setting(WAITING_SETTING, json.dumps(left) if left else None)
        return notes

    # -- live traffic (the cluster map) -------------------------------------------------

    def traffic(self, now: float | None = None) -> dict:
        """Requests of the last minute and the last 15 minutes, per app and per backend, read from the
        upstream logs nginx writes for every proxied app (mas_upstream format)."""
        now = now or time.time()
        if self._traffic_cache and now - self._traffic_cache[0] < TRAFFIC_CACHE_S:
            return self._traffic_cache[1]
        peers = {s["address"]: s for s in self.db.list_cluster_servers() if s["address"]}
        apps = []
        for app in self.db.list_apps():
            if app["mode"] != "managed" or ServiceType(app["type"]) not in PROXY_TYPES or not app.get("domain"):
                continue
            counts: dict[str, dict] = {}
            for at, addr, status, took in self._follow(app["id"], now):
                age = now - at
                if age > WINDOW_LONG or age < -5:  # lines are not always in time order
                    continue
                c = counts.setdefault(addr, {"minute": 0, "quarter": 0, "errors": 0, "time": 0.0})
                c["quarter"] += 1
                c["minute"] += age <= WINDOW_SHORT
                c["errors"] += status.startswith("5") or status == "-"
                c["time"] += took
            configured = self.deployer._upstream_servers(app)
            backends = []
            for addr in list(dict.fromkeys([*configured, *counts])):
                if addr == "-":
                    continue
                host_part = addr.rsplit(":", 1)[0]
                c = counts.get(addr, {"minute": 0, "quarter": 0, "errors": 0, "time": 0.0})
                server = "self" if host_part in ("127.0.0.1", "localhost", self.address()) else \
                    (peers[host_part]["id"] if host_part in peers else None)
                backends.append({"address": addr, "server": server, "configured": addr in configured,
                                 "requests_minute": c["minute"], "requests_15min": c["quarter"],
                                 "errors_15min": c["errors"],
                                 "avg_ms": round(c["time"] / c["quarter"] * 1000) if c["quarter"] else None})
            apps.append({"id": app["id"], "name": app["name"], "domain": app["domain"], "backends": backends})
        result = {"at": now, "window_s": [WINDOW_SHORT, WINDOW_LONG], "apps": apps}
        self._traffic_cache = (now, result)
        return result

    def _follow(self, app_id: str, now: float) -> deque:
        """The requests of the last 15 minutes of an app, kept in memory: only the lines nginx added
        since the previous call are read (the end of the log the first time, or after a rotation)."""
        path = f"/var/log/nginx/mas-app-{app_id}.upstream.log"
        state = self._tails.setdefault(app_id, {"inode": None, "offset": 0, "entries": deque()})
        fid = self.host.file_id(path)
        if fid is None:
            state["entries"].clear()
            return state["entries"]
        if fid[0] != state["inode"] or fid[1] < state["offset"]:  # first time, rotated or truncated
            data = self.host.read_tail(path, UPSTREAM_TAIL)
            state.update(inode=fid[0], offset=fid[1])
            state["entries"].clear()
        else:
            data = self.host.read_from(path, state["offset"], UPSTREAM_TAIL)
            cut = data.rfind(b"\n") + 1
            data = data[:cut]
            state["offset"] += cut
        entries = state["entries"]
        for line in data.decode("utf-8", "replace").splitlines():
            parts = line.split()
            if len(parts) < 4 or len(parts) % 2:
                continue
            try:
                at, took = float(parts[0]), float(parts[-1]) if parts[-1] != "-" else 0.0
            except ValueError:
                continue
            # "msec 10.0.0.2:7101, 127.0.0.1:7100 502, 200 0.31": a retry; the last backend answered
            tried = (len(parts) - 2) // 2
            entries.append((at, parts[tried].rstrip(","), parts[2 * tried].rstrip(","), took))
        while entries and now - entries[0][0] > WINDOW_LONG:
            entries.popleft()
        return entries

    # -- copies of an app (this server drives) ------------------------------------------

    def set_app_servers(self, app: dict, server_ids: list[int]) -> list[str]:
        if app["mode"] != "managed" or ServiceType(app["type"]) not in PROXY_TYPES or app.get("replica_of"):
            raise ClusterError("only Node.js, Next.js and Python apps deployed here can run on other servers")
        known = {s["id"]: s for s in self.db.list_cluster_servers()}
        unknown = [i for i in server_ids if i not in known]
        if unknown:
            raise ClusterError(f"unknown servers: {unknown}")
        before = json.loads(app.get("cluster") or "[]")
        notes = []
        waiting = self._json(WAITING_SETTING, {})
        if waiting.pop(app["id"], None) is not None:  # a person chose: nothing comes back by itself anymore
            self.db.set_setting(WAITING_SETTING, json.dumps(waiting) if waiting else None)
        for sid in set(before) - set(server_ids):  # copies to remove
            try:
                self._call(known[sid], "DELETE", f"/api/cluster/copies/{app['id']}")
                notes.append(f"copy removed from {known[sid]['name']}")
            except ClusterError as exc:
                notes.append(str(exc))
        self.db.update_app(app["id"], cluster=json.dumps(sorted(set(server_ids))) if server_ids else None)
        return notes

    def spread(self, app: dict, sha: str, rlog: ReleaseLog) -> Callable[[], list[str]]:
        """Ask every chosen server to build ``sha``; the returned function waits for the copies."""
        resting = self.in_maintenance()
        servers = [s for s in self.db.list_cluster_servers()
                   if s["id"] in json.loads(app.get("cluster") or "[]") and s["id"] not in resting]
        if resting and not servers:
            return lambda: []
        try:  # the copies must never stop the deploy of this server
            gh = self.deployer.client_for(app)
            installation = app["installation_id"] or gh.installation_for(app["repo"])
            commit = gh.commit(installation, app["repo"], sha)
            env = decrypt_env(self._fernet(), app["env"])
            # the other servers get a token for this repository only, read only, revoked once they have built:
            # never the token Mas holds (a GitLab personal token, a GitHub token of every repository)
            token, revoke = gh.clone_token(installation, app["repo"])
        except Exception as exc:  # noqa: BLE001 - GitHub, the secret key: reported, the copies are skipped
            rlog.line(f"warning: no copy on the other servers this time ({exc})")
            return lambda: []
        spec = {"name": app["name"], "repo": app["repo"], "branch": app["branch"], "type": app["type"],
                "build_command": app["build_command"], "start_command": app["start_command"],
                "root_dir": app["root_dir"], "env": env,
                "git_host": gh.url if getattr(gh, "source", "github") == "gitlab" else None}
        rlog.step(f"Building the copies on {', '.join(s['name'] for s in servers)}")
        results: dict[int, Any] = {}

        def one(server: dict) -> None:
            try:
                started = self._call(server, "PUT", f"/api/cluster/copies/{app['id']}", {
                    "leader": self.name(), "spec": spec, "sha": sha, "git_token": token,
                    "message": commit.get("message"), "author": commit.get("author")}, timeout=30)
                deadline = time.monotonic() + BUILD_TIMEOUT
                while time.monotonic() < deadline:
                    r = self._call(server, "GET", f"/api/cluster/copies/{app['id']}/releases/{started['release_id']}")
                    if r["status"] in ("live", "failed", "superseded"):
                        results[server["id"]] = (r["status"] == "live", r.get("error"),
                                                 peer_ports(started.get("ports")))
                        return
                    time.sleep(3)
                results[server["id"]] = (False, "timed out", [])
            except (ClusterError, KeyError, TypeError) as exc:
                results[server["id"]] = (False, str(exc), [])

        threads = [threading.Thread(target=one, args=(s,), daemon=True) for s in servers]
        for t in threads:
            t.start()

        revoked = threading.Event()

        def revoke_once() -> None:
            if not revoked.is_set():
                revoked.set()
                revoke()

        def wait() -> list[str]:
            try:
                for t in threads:
                    t.join()
            finally:
                revoke_once()
            backends = []
            for s in servers:
                ok, error, ports = results.get(s["id"], (False, "no answer", []))
                if ok and s["address"]:
                    host = f"[{s['address']}]" if ":" in s["address"] else s["address"]
                    found = [f"{host}:{p}" for p in ports]
                    backends += found
                    rlog.line(f"{s['name']}: copy live on {', '.join(found)}")
                else:
                    rlog.line(f"warning: {s['name']}: copy not available ({error}); left out of the load balancer")
            return backends

        wait.abandon = revoke_once  # type: ignore[attr-defined] - this build failed: the copies' token goes now
        return wait

    # -- copies of an app of another server (this server is driven) ---------------------

    def put_copy(self, app_id: str, body: dict) -> dict:
        address = self.address()
        if not address:
            raise ClusterError("this server has no private address: set it on its Servers page")
        spec = body.get("spec") or {}
        source = _GivenSource(body.get("sha"), body.get("message"), body.get("author"), body.get("git_token"),
                              spec.get("git_host"))
        app = self.db.get_app(app_id)
        # the apps of a primary that was replaced are the very ones its successor copies here
        returning = bool(app) and app["mode"] == "managed" and app["repo"] == spec.get("repo") \
            and self.superseded() is not None
        if app and not app.get("replica_of") and not returning:
            raise ClusterError(f"an app {app_id} of this server already exists")
        app_type = ServiceType(spec.get("type", "unknown"))
        if app_type not in PROXY_TYPES:
            raise ClusterError("only Node.js, Next.js and Python apps can have copies")
        fields = {"name": spec.get("name") or app_id, "repo": spec["repo"], "branch": spec["branch"],
                  "type": app_type.value, "build_command": spec.get("build_command"),
                  "start_command": spec.get("start_command"), "root_dir": spec.get("root_dir") or "",
                  "env": encrypt_env(self._fernet(), spec.get("env") or {}) if spec.get("env") else None,
                  "bind": address, "replica_of": str(body.get("leader") or "another Mas")[:60], "auto_deploy": 0}
        if spec.get("memory_mb"):
            fields["resources"] = json.dumps({"memory_mb": spec["memory_mb"]})
        if app and not app.get("replica_of"):  # its address is served by the new primary
            fields |= {"domain": None, "aliases": None, "cluster": None, "cluster_backends": None}
        if app is None:
            self.db.create_app(app_id, mode="managed", domain=None, installation_id=None,
                               port=allocate_port(self.host, self.config, self.db), **fields)
        else:
            self.db.update_app(app_id, **fields)
        app = self.db.get_app(app_id)
        rid = self.db.create_release(app_id, "cluster", fields["replica_of"], body.get("sha"))
        self.deployer.sources[rid] = source  # before the worker can pick the release up
        self.deployer.queue.put(rid)
        self.deployer._start_worker()
        return {"release_id": rid, "ports": [p for _, p in app_instances(app)]}

    def copy_release(self, app_id: str, release_id: int) -> dict:
        r = self.db.get_release(release_id)
        if r is None or r["app_id"] != app_id:
            raise ClusterError("unknown release")
        return {"status": r["status"], "error": r["error"]}

    def delete_copy(self, app_id: str) -> list[str]:
        app = self.db.get_app(app_id)
        if app is None:
            return []
        if not app.get("replica_of"):
            raise ClusterError(f"{app_id} is an app of this server, not a copy")
        try:
            return self.deployer.remove_app(app_id, purge_files=True)
        except DeployError as exc:
            raise ClusterError(str(exc)) from None


def _answers(address: str) -> bool:
    """Does a Mas still listen on that address (its dashboard port on the private network)?"""
    for port in (7070, 443, 80):
        try:
            with socket.create_connection((address, port), timeout=3):
                return True
        except OSError:
            continue
    return False


class _GivenSource:
    """Stands for the GitHub App when another Mas provides the commit and a clone token."""

    def __init__(self, sha: str | None, message: str | None, author: str | None, token: str | None,
                 git_host: str | None = None) -> None:
        if not sha or not token:
            raise ClusterError("a copy needs the commit and a clone token")
        self.sha, self.message, self.author, self._token = sha, message or "", author, token
        self.git_host = None
        if git_host:  # an app of the primary's GitLab
            from mas.gitlab import GitLabError, clean_url
            try:
                self.git_host = clean_url(git_host)
            except GitLabError as exc:
                raise ClusterError(str(exc)) from None

    def clone_url(self, repo: str) -> str:
        return f"{self.git_host}/{repo}.git" if self.git_host else f"https://github.com/{repo}.git"

    def auth_env(self, token: str) -> dict[str, str]:
        from mas.github import git_auth_env
        from mas.gitlab import auth_env
        return auth_env(self.git_host, token) if self.git_host else git_auth_env(token)

    def installation_for(self, repo: str) -> int:
        return 0

    def commit(self, installation_id: int, repo: str, ref: str) -> dict:
        return {"sha": self.sha, "message": self.message, "author": self.author}

    def token(self, installation_id: int) -> str:
        return self._token
