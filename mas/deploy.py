"""Deployment pipeline (phase 3).

Managed apps live in ``/srv/mas/apps/<app>/``::

    releases/<sha>/   one checkout per deployed commit (5 kept)
    current -> releases/<sha>   switched atomically
    .home/            HOME of the dedicated user mas-<app>

Steps: clone, build (as mas-<app>), switch ``current``, (re)start the
generated systemd unit, write the nginx vhost (backup + nginx -t), get a
certificate, health check. A failed health check puts the previous release
back.

Adopted apps are services found by the scan whose folder is a GitHub
checkout: Mas fetches and resets that folder in place (refusing local
changes), rebuilds, and restarts it through its existing manager.

Deployments run one at a time (thread lock + file lock shared with the CLI).
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import queue
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from mas import phpfpm, selinux
from mas import templates
from mas.acme import AcmeError, certbot_options
from mas.actions import ActionError, available_actions, run_action
from mas.collectors import ScanContext
from mas.collectors import nginx as nginx_collector
from mas.collectors.ports import parse_ss_tcp
from mas.collectors.processes import load_users
from mas.config import Config
from mas.db import Database
from mas.dns import server_ips
from mas.domains import check_app, describe
from mas.envcrypt import EnvError, decrypt_env, load_fernet, shell_env_file, systemd_env_file
from mas.health import _resolve
from mas.github import GitHubApp, GitHubError, git_auth_env


def clone_url(client, repo: str) -> str:
    """Where git fetches an app's code: its client says (GitHub, GitLab); a copy's source is on GitHub."""
    return client.clone_url(repo) if hasattr(client, "clone_url") else f"https://github.com/{repo}.git"


def clone_env(client, token: str) -> dict[str, str]:
    return client.auth_env(token) if hasattr(client, "auth_env") else git_auth_env(token)
from mas.host import BACKUP_ELSEWHERE, Host
from mas.models import Service, ServiceType

log = logging.getLogger(__name__)

APP_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,22}[a-z0-9])?$")
CERT_HOLD_SECONDS = 3600
# Refusals a retry within the hour cannot change: the name is forbidden, or a limit is reached.
CERT_FINAL_RE = re.compile(r"forbidden by policy|rateLimited|too many (?:failed authorizations|certificates|new orders|"
                           r"registrations)[^.]*|blocklist|rejectedIdentifier", re.I)
RESERVED_APP_IDS = frozenset({"supabase",  # its nginx site is mas-app-supabase.conf, as an app's would be
                              # its backups would be named mas-<date>.tar.gz, as Mas's own are (off-site copy)
                              "mas",
                              # fixed routes under /api/apps/: a token limited to an app of that name would reach them
                              "freeze", "deploy-all", "adopt"})
DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+){1,10}")  # owner/name, or a GitLab group/subgroup/name
BRANCH_RE = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,200}$")
PROXY_TYPES = {ServiceType.NEXTJS, ServiceType.NODE, ServiceType.PYTHON}
BASE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# 00-: conf.d is read in name order, and its log formats must come before the sites that use them (on the conf.d
# layout of Fedora, Arch, openSUSE and Alpine, the sites of Mas are in the same folder: mas-app-* < mas-maps).
UPGRADE_MAP_PATH = "/etc/nginx/conf.d/00-mas-maps.conf"
OLD_UPGRADE_MAP_PATH = "/etc/nginx/conf.d/mas-maps.conf"
NGINX_CONF = "/etc/nginx/nginx.conf"
MAIN_D = "/etc/nginx/main.d"
# Alpine includes conf.d at the top level of nginx.conf (for load_module-like snippets) and its sites from http.d:
# Mas's maps and sites in conf.d would then sit outside http {} and nginx refuses them. deploy/install.sh moves that
# include to main.d; a server set up without the installer gets the same change on its first deploy.
_TOP_CONFD = re.compile(r"^include[ \t]+/etc/nginx/conf\.d/\*\.conf;[ \t]*$", re.M)
_HTTP_OPEN = re.compile(r"^[ \t]*http[ \t]*\{[^\n]*$", re.M)
_INNER_CONFD = re.compile(r"^[ \t]+include[ \t]+(/etc/nginx/)?conf\.d/\*\.conf", re.M)


def confd_in_http(conf: str) -> str | None:
    """nginx.conf with conf.d read inside http {} (a top-level conf.d include moved to main.d), or None when it
    already is, or there is no http block to put it in."""
    opening = _HTTP_OPEN.search(conf)
    if opening is None:
        return None
    fixed = _TOP_CONFD.sub(f"include {MAIN_D}/*.conf;", conf, count=1)
    if not _INNER_CONFD.search(fixed):
        opening = _HTTP_OPEN.search(fixed)
        fixed = fixed[:opening.end()] + "\n    include /etc/nginx/conf.d/*.conf;" + fixed[opening.end():]
    return None if fixed == conf else fixed


def _ours(name: str) -> bool:
    return name.startswith(("mas", "00-mas"))
ENV_DIR = "/etc/mas/apps"


class DeployError(Exception):
    pass


class PendingEnvError(DeployError):
    """The app waits for variables only a human may fill (see mas.agent): nothing is built."""

    def __init__(self, app_id: str, names: list[str]) -> None:
        self.app_id, self.names = app_id, names
        super().__init__(f"app {app_id} is waiting for variables: {', '.join(names)}. A human must fill them in "
                         f"the dashboard (Apps → {app_id} → Variables), which then deploys it")


def pending_env(app: dict | None) -> list[str]:
    """Names of the variables an app waits for before its first build (empty: none)."""
    try:
        names = json.loads((app or {}).get("pending_env") or "[]")
    except ValueError:
        return []
    return [n for n in names if isinstance(n, str)]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# -- naming ----------------------------------------------------------------


@dataclass
class AppPaths:
    base: str
    releases: str
    current: str
    home: str


def preview_access(db: Database, app: dict) -> list[str] | None:
    """Addresses allowed on a preview (None: not a preview, nginx is open as usual)."""
    if app.get("environment") != "preview":
        return None
    meta = json.loads(db.get_setting(f"preview:{app['id']}") or "null") or {}
    raw = json.loads(db.get_setting(f"previews:{meta.get('parent')}") or "null") or {}
    return [str(n) for n in raw.get("allow", [])]


# Read by root's own programs (runuser, and the libraries it loads) before any switch to the app's user: an app
# variable such as PATH=bin:/usr/bin with a bin/runuser in the repository, or LD_PRELOAD=./x.so, would run the
# repository's code as root. These never reach a root process: they are set after the switch (`env K=V`).
ROOT_UNSAFE_ENV = re.compile(r"^(PATH|LD_\w+|GCONV_PATH|GETCONF_DIR|HOSTALIASES|LOCALDOMAIN|LOCPATH|MALLOC_\w+|"
                             r"NIS_PATH|NLSPATH|RESOLV_HOST_CONF|RES_OPTIONS|TZDIR|GLIBC_TUNABLES|BASH_ENV|ENV|IFS|"
                             r"SHELLOPTS|BASHOPTS|PS4|PYTHON\w*|PERL5\w*|PERLLIB|RUBY\w*|NODE_OPTIONS)$")


def as_user(argv: list[str], user: str | None, env: dict, tool_path: str) -> tuple[list[str], dict]:
    """(argv, env) to run argv as user (None: as is, no switch) with the app's variables, none of which can steer
    a root process: root gets Mas's own PATH and no loader variable; those the app set are applied after the
    switch, by `env` running as the user."""
    safe = {k: v for k, v in env.items() if not ROOT_UNSAFE_ENV.match(k)}
    moved = [f"{k}={v}" for k, v in env.items() if ROOT_UNSAFE_ENV.match(k)]
    safe["PATH"] = tool_path
    if user is None:
        return argv, safe  # nothing switches: the unsafe ones are dropped (this process is not the app's)
    return ["runuser", "-u", user, "--", *(["env", *moved] if moved else []), *argv], safe


def app_paths(config: Config, app_id: str) -> AppPaths:
    base = f"{config.apps_dir.rstrip('/')}/{app_id}"
    return AppPaths(base, f"{base}/releases", f"{base}/current", f"{base}/.home")


def set_aside(host, path: str) -> str | None:
    """Move the folder of a removed app or service to ``<path>.removed-<date>``: its data stays on the disk, and a
    new app or service later given the same name starts empty instead of taking it over (a token deleting a
    password manager, then making a service of its own under that name, would otherwise mount its vault)."""
    if not host.is_dir(path) or host.is_symlink(path):
        return None
    aside = f"{path}.removed-{time.strftime('%Y%m%d-%H%M%S')}"
    n = 1
    while host.exists(aside):
        n += 1
        aside = f"{path}.removed-{time.strftime('%Y%m%d-%H%M%S')}-{n}"
    host.rename(path, aside)
    return aside


def app_user(app_id: str) -> str:
    return f"mas-{app_id}"


# Init systems whose services are /etc/init.d scripts Mas writes for the apps (systemd has units).
INIT_SCRIPTS = ("openrc", "sysvinit")
# runit: one folder per service, with its ``run`` script; a link in /var/service turns it on.
RUNIT_SV = "/etc/sv"
# dinit: a service file in /etc/dinit.d, whose run script Mas keeps in /etc/mas/dinit (root's only); enabled
# means linked in /etc/dinit.d/boot.d.
DINIT_D = "/etc/dinit.d"
DINIT_RUN = "/etc/mas/dinit"


def unit_name(app_id: str) -> str:
    return f"mas-app-{app_id}.service"


def unit_path(app_id: str, init: str = "systemd") -> str:
    return unit_file(unit_name(app_id), init)


def unit_file(unit: str, init: str = "systemd") -> str:
    """Where the service of an app instance is defined: a systemd unit, on OpenRC and sysvinit an /etc/init.d script
    named like the unit without ``.service`` (``rc-service mas-app-blog restart``, ``service mas-app-blog restart``),
    on runit the ``run`` script of its folder in /etc/sv (``sv restart mas-app-blog``)."""
    if init in INIT_SCRIPTS:
        return f"/etc/init.d/{unit.removesuffix('.service')}"
    if init == "runit":
        return f"{RUNIT_SV}/{unit.removesuffix('.service')}/run"
    if init == "dinit":
        return f"{DINIT_D}/{unit.removesuffix('.service')}"
    return f"/etc/systemd/system/{unit}"


def unit_companions(path: str, init: str = "systemd") -> list[str]:
    """Files that go with a service file and away with it: the run script of a dinit service."""
    return [f"{DINIT_RUN}/{PurePosixPath(path).name}.run"] if init == "dinit" else []


def unit_holder(path: str, init: str = "systemd") -> str:
    """What goes when the service goes: the file, or on runit the service folder of the ``run`` script."""
    return str(PurePosixPath(path).parent) if init == "runit" else path


def unit_of(path: str, init: str = "systemd") -> str:
    """The unit name (``mas-app-<id>[.n].service``) of a file ``unit_file`` gives."""
    name = PurePosixPath(unit_holder(path, init)).name
    return name if name.endswith(".service") else f"{name}.service"


def extra_unit_glob(app_id: str, init: str = "systemd") -> str:
    """Files of the instances after the first (``mas-app-<id>.<n>``)."""
    if init == "runit":
        return f"{RUNIT_SV}/mas-app-{app_id}.*/run"
    if init == "dinit":
        return f"{DINIT_D}/mas-app-{app_id}.*"
    return f"/etc/init.d/mas-app-{app_id}.*" if init in INIT_SCRIPTS else f"/etc/systemd/system/mas-app-{app_id}.*.service"


def extra_unit_paths(host: Host, app_id: str, init: str = "systemd") -> list[str]:
    """The files of the instances after the first: ``mas-app-<id>.<n>`` only, never a copy or another file whose name
    starts the same way (in /etc/init.d, a copy of the script would stop the app itself)."""
    pattern = re.compile(rf"mas-app-{re.escape(app_id)}\.\d+" + (r"\.service" if init == "systemd" else ""))
    return [p for p in host.glob(extra_unit_glob(app_id, init))
            if pattern.fullmatch(PurePosixPath(unit_holder(p, init)).name)]


def shell_env_path(app_id: str) -> str:
    """The app's variables for its OpenRC script (sourced by root, every value single-quoted)."""
    return f"{ENV_DIR}/{app_id}.env.sh"


def app_log(unit: str) -> str:
    """Output of an app instance on OpenRC, sysvinit and runit (systemd keeps it in the journal)."""
    return f"/var/log/mas/{unit.removesuffix('.service')}.log"


# Where nginx sites live. Debian and Ubuntu: a file in sites-available, enabled by a link in sites-enabled. The other
# distributions (Fedora, RHEL and its rebuilds, Arch, openSUSE) have no such folders: one file in conf.d, which the
# installer makes sure nginx.conf includes. Set from the server by ``detect_layout`` (the Deployer does it).
LAYOUT = {"debian": True}


def detect_layout(host: Host) -> str:
    # Alpine ships http.d and no conf.d: Mas then uses conf.d too, and reads it inside http {} (place_confd_in_http).
    debian = host.is_dir("/etc/nginx/sites-enabled") or not (
        host.is_dir("/etc/nginx/conf.d") or host.is_dir("/etc/nginx/http.d"))
    LAYOUT["debian"] = debian
    # IPv6 turned off (ipv6.disable=1, some containers): no [::] listen, or nginx refuses the whole configuration.
    templates.IPV6["on"] = host.exists("/proc/net/if_inet6") or not host.is_dir("/proc/net")
    version = host.run(["nginx", "-v"], timeout=10)
    found = templates.nginx_version((version.stderr + version.stdout) if version is not None else "")
    templates.HTTP2_DIRECTIVE["on"] = found is not None and found >= (1, 25, 1)
    return "sites-enabled" if debian else "conf.d"


def vhost_paths(app_id: str) -> tuple[str, str]:
    """(file, enabled path) of a site of Mas: the same path twice on a conf.d layout (nothing to link)."""
    if not LAYOUT["debian"]:
        path = f"/etc/nginx/conf.d/mas-app-{app_id}.conf"
        return path, path
    return (f"/etc/nginx/sites-available/mas-app-{app_id}.conf", f"/etc/nginx/sites-enabled/mas-app-{app_id}.conf")


def env_file(app_id: str) -> str:
    return f"{ENV_DIR}/{app_id}.env"


MAX_INSTANCES = 16
BACKEND_RE = re.compile(r"^(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?):(\d{1,5})$")


def app_instances(app: dict) -> list[tuple[str, int]]:
    """(systemd unit, port) of every local instance. The first keeps the historical unit name;
    the others are ``mas-app-<id>.<n>.service`` (app ids have no dot: no clash with another app)."""
    ports = [app["port"], *json.loads(app.get("extra_ports") or "[]")]
    return [(unit_name(app["id"]) if i == 0 else f"mas-app-{app['id']}.{i + 1}.service", p)
            for i, p in enumerate(ports) if p]


def app_resources(app: dict) -> dict:
    """{memory_mb, sleep_after_min, autoscale: {min, max}} of an app (mas.resources); {} when unset."""
    try:
        value = json.loads(app.get("resources") or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def app_aliases(app: dict) -> list[str]:
    return json.loads(app.get("aliases") or "[]")


def app_names(app: dict) -> list[str]:
    """Every name the app answers to: its domain, then its aliases."""
    return [app["domain"], *app_aliases(app)] if app.get("domain") else []


def app_backends(app: dict) -> list[str]:
    return json.loads(app.get("backends") or "[]")


def _local_backend(name: str) -> str | None:
    """The loopback, link-local, unspecified or multicast address a backend name leads to, if any."""
    import ipaddress
    import socket
    try:
        addresses = [name] if re.fullmatch(r"[0-9.]+|[0-9A-Fa-f:]+", name) else \
            [i[4][0] for i in socket.getaddrinfo(name, None, type=socket.SOCK_STREAM)]
    except OSError:
        return None  # not resolvable here: nginx refuses it at the reload
    for raw in addresses:
        try:
            ip = ipaddress.ip_address(raw.split("%", 1)[0])
        except ValueError:
            continue
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            return str(ip)
    return None


def validate_backends(backends: list[str]) -> list[str]:
    out = []
    for b in backends:
        b = b.strip()
        if not b:
            continue
        m = BACKEND_RE.fullmatch(b)
        if not m or not 0 < int(m.group(1)) < 65536:
            raise DeployError(f"backend {b!r}: use host:port, e.g. 10.0.0.12:3000")
        if (bad := _local_backend(b.rsplit(":", 1)[0].strip("[]"))):
            # this server's own services (Mas, databases) or the cloud metadata would answer on the app's domain;
            # more instances on this server are the "instances" setting, not a backend
            raise DeployError(f"backend {b!r}: {bad} is this server or a link-local address, not another server")
        out.append(b)
    if len(out) > MAX_INSTANCES:
        raise DeployError(f"at most {MAX_INSTANCES} backends")
    return list(dict.fromkeys(out))


# -- validation & creation ---------------------------------------------------


def validate_app(app_id: str, repo: str, branch: str, domain: str | None, app_type: str) -> None:
    if not APP_ID_RE.fullmatch(app_id):
        raise DeployError("app id: 1-24 chars, lowercase letters, digits and dashes")
    if app_id in RESERVED_APP_IDS:
        raise DeployError(f"the app id {app_id} is reserved by Mas")
    if not REPO_RE.fullmatch(repo):
        raise DeployError("repository must look like owner/name")
    if ".." in repo:
        raise DeployError("invalid repository")
    if not BRANCH_RE.fullmatch(branch):
        raise DeployError("invalid branch name")
    if domain and not DOMAIN_RE.fullmatch(domain):
        raise DeployError(f"invalid domain: {domain}")
    if app_type not in {t.value for t in ServiceType} or app_type == "unknown":
        raise DeployError("type must be one of nextjs, node, python, static, php")


CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
ROOT_DIR_RE = re.compile(r"^(?:[A-Za-z0-9_][A-Za-z0-9._-]*)(?:/[A-Za-z0-9_][A-Za-z0-9._-]*)*$")


def validate_commands(build_command: str | None, start_command: str | None, root_dir: str | None) -> None:
    """Commands end up in a systemd unit / shell: one line, no control characters.
    root_dir is served by nginx: a relative path inside the release, never ``..``."""
    for label, value in (("build command", build_command), ("start command", start_command)):
        if value and CONTROL_RE.search(value):
            raise DeployError(f"{label}: one line, no control characters")
    if root_dir and (not ROOT_DIR_RE.fullmatch(root_dir) or ".." in root_dir.split("/")):
        raise DeployError("folder to serve: a relative path such as public or dist/site")


PERSIST_SETTING = "persist:{}"
WEIGHTS_SETTING = "balance_weights"  # JSON {"self" or a server address: share of the visits} (mas.balance)
MAX_PERSIST = 10
# made by the build, or the repository itself: never kept across releases
PERSIST_REFUSED = {".git", "node_modules", ".venv", "venv", ".next", "vendor", "__pycache__", "dist", "build", "out"}


def check_persistent(dirs: list) -> list[str]:
    """Folders of a release kept from one deploy to the next (uploads, a SQLite database, a cache of the app)."""
    if not isinstance(dirs, list) or len(dirs) > MAX_PERSIST:
        raise DeployError(f"at most {MAX_PERSIST} folders")
    out: list[str] = []
    for raw in dirs:
        d = str(raw or "").strip().strip("/")
        if not d:
            continue
        if not ROOT_DIR_RE.fullmatch(d) or ".." in d.split("/") or len(d) > 200:
            raise DeployError(f"{d!r}: a relative folder of the repository, such as public/uploads or data")
        if d.split("/")[0] in PERSIST_REFUSED or d.split("/")[-1] in PERSIST_REFUSED:
            raise DeployError(f"{d}: made by the build, it cannot be kept between releases")
        if d not in out:
            out.append(d)
    for a in out:
        for b in out:
            if a != b and b.startswith(a + "/"):
                raise DeployError(f"{b} is inside {a}: keep {a} only")
    return out


def used_ports(host: Host, db: Database) -> set[int]:
    used = {p for a in db.list_apps() for _, p in app_instances(a)}
    res = host.run(["ss", "-tlnH"])
    if res is not None and res.ok:
        used |= {s.port for s in parse_ss_tcp(res.stdout) if s.port}
    return used


def allocate_port(host: Host, config: Config, db: Database) -> int:
    used = used_ports(host, db)
    for port in range(config.port_min, config.port_max + 1):
        if port not in used:
            return port
    raise DeployError(f"no free port between {config.port_min} and {config.port_max}")


def domain_conflict(host: Host, domain: str, own_files: set[str]) -> str | None:
    """File of an existing vhost already serving ``domain`` (other than ours)."""
    sites = nginx_collector.collect(ScanContext(host))
    for site in sites:
        if domain in site.names and not set(site.files) <= own_files:
            return ", ".join(f for f in site.files if f not in own_files)
    return None


def replacement_plan(host: Host, svc: Service, apps: list[dict]) -> tuple[str, list[str], list[str]]:
    """(domain, aliases, nginx files) for an app replacing the site of ``svc``.

    The app takes every name of the nginx site(s) behind the service; their files must serve nothing else."""
    if not svc.nginx_files or not svc.domains:
        raise DeployError("only a site nginx serves on a domain can be replaced by an app")
    sites = nginx_collector.collect(ScanContext(host))
    chosen = [s for s in sites if set(s.files) & set(svc.nginx_files)]
    files = list(dict.fromkeys(f for s in chosen for f in s.files))
    from mas.removesite import OWN_FILES
    own = [f for f in files if OWN_FILES.match(PurePosixPath(f).name)]
    if own:  # the dashboard of Mas (mas.conf), its maps, its apps: an app taking them over would serve its address
        raise DeployError(f"{', '.join(own)} belongs to Mas: it cannot be replaced by an app")
    for other in sites:
        shared = set(other.files) & set(files)
        if other not in chosen and shared:
            raise DeployError(f"{', '.join(sorted(shared))} also serves {', '.join(other.names) or 'another site'}: "
                              "move that site to its own file first")
    names = [n.lower() for n in dict.fromkeys(n for s in chosen for n in s.names) if DOMAIN_RE.fullmatch(n.lower())]
    if not names:
        raise DeployError("the site has no domain name Mas can take over")
    domain = svc.domains[0].lower() if svc.domains[0].lower() in names else names[0]
    taken = {n for a in apps for n in app_names(a)}
    clash = [n for n in names if n in taken]
    if clash:
        raise DeployError(f"{', '.join(clash)} already belongs to a Mas app")
    return domain, [n for n in names if n != domain], files


def suggest_start_command(app_type: ServiceType, files: set[str]) -> str | None:
    if app_type == ServiceType.PYTHON:
        if "manage.py" in files:
            return ".venv/bin/gunicorn --bind 127.0.0.1:$PORT config.wsgi"
        return ".venv/bin/uvicorn main:app --host 127.0.0.1 --port $PORT"
    return None


# -- health check --------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D102 - keep 3xx as the answer
        return None


def http_health(url: str, host_header: str | None, timeout: float) -> tuple[bool, str]:
    """Poll ``url`` until it answers with a status < 500 or ``timeout`` expires."""
    opener = urllib.request.build_opener(_NoRedirect)
    deadline = time.monotonic() + timeout
    last = "no answer"
    while True:
        req = urllib.request.Request(url, headers={"Host": host_header} if host_header else {})
        try:
            with opener.open(req, timeout=5) as resp:
                return True, f"HTTP {resp.status}"
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return True, f"HTTP {exc.code}"
            last = f"HTTP {exc.code}"
        except (urllib.error.URLError, OSError) as exc:
            last = str(getattr(exc, "reason", exc))
        if time.monotonic() >= deadline:
            return False, last
        time.sleep(2)


# -- logging ---------------------------------------------------------------------


SECRET_NAME = re.compile(r"PASS|SECRET|TOKEN|KEY|PRIVATE|CREDENTIAL|AUTH|SALT|DSN|COOKIE|SESSION|SIGN", re.I)


def secret_values(values) -> set[str]:
    """The values of variables that must never be shown in a log: plain words ("production", "true") stay readable;
    anything that looks like a key, a password or a URL goes, and every value of a variable named like a secret
    (DB_PASSWORD=hunter2), however short."""
    pairs = values.items() if isinstance(values, dict) else ((None, v) for v in values)
    found = set()
    for key, v in pairs:
        v = "" if v is None else str(v)
        secret_name = key is not None and SECRET_NAME.search(str(key)) is not None
        if (secret_name and len(v) >= 4) or len(v) >= 16 or (len(v) >= 8 and not v.isalpha()):
            found.add(v)
    return found


class ReleaseLog:
    SECRET_RE = re.compile(r"(x-access-token:|AUTHORIZATION: basic )\S+", re.I)

    MAX_BYTES = 10 * 1024 * 1024  # shared logs (nginx.log, restart-all.log...) are reopened for every write

    def __init__(self, path: Path, echo: Callable[[str], None] | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > self.MAX_BYTES:
                path.replace(path.with_name(path.name + ".1"))  # one older copy kept, so a log never fills the disk
        except OSError:
            pass
        self.path = path
        self._fh = open(path, "a", encoding="utf-8", buffering=1)
        self._echo = echo
        self._secrets: list[str] = []
        self.broken = False  # stopped writing: the disk is full, or the build printed too much
        self._written = 0

    MAX_WRITE = 50 * 1024 * 1024  # one build's log at most: a build printing in a loop never fills the disk

    def hide(self, values) -> None:
        """Values never written to the log (the app's variables, which the build gets): a build that prints its
        environment shows *** in their place."""
        # Plain words ("production", "true") stay readable; anything that looks like a key, a password or a URL goes,
        # and every value of a variable named like a secret (DB_PASSWORD=hunter2), however short.
        self._secrets = sorted(set(self._secrets) | secret_values(values), key=len, reverse=True)

    def line(self, text: str) -> None:
        text = self.SECRET_RE.sub(r"\1***", text)
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, "***")
        if not self.broken:
            entry = f"{time.strftime('%H:%M:%S')} {text}\n"
            try:
                if self._written + len(entry) > self.MAX_WRITE:
                    self._fh.write(f"{time.strftime('%H:%M:%S')} [mas] log cut at {self.MAX_WRITE // 1024 ** 2} MB\n")
                    self.broken = True
                else:
                    self._fh.write(entry)
                    self._written += len(entry)
            except OSError:  # a full disk: the deploy goes on to its own error, never stopped by its log
                self.broken = True
        if self._echo:
            self._echo(text)

    def step(self, text: str) -> None:
        self.line(f"==> {text}")

    def close(self) -> None:
        try:
            self._fh.close()
        except OSError:
            pass


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        try:
            import fcntl
        except ImportError:  # Windows dev machines
            yield
            return
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# -- pipeline ----------------------------------------------------------------------


class Deployer:
    def __init__(
        self,
        host: Host,
        config: Config,
        db: Database,
        github: Callable[[], GitHubApp | None],
        find_service: Callable[[str], Service | None] = lambda _id: None,
        health_check: Callable[[str, str | None, float], tuple[bool, str]] = http_health,
        on_change: Callable[[], None] | None = None,
        resolver: Callable[[str], list[str]] = _resolve,
    ) -> None:
        self.host, self.config, self.db = host, config, db
        detect_layout(host)
        self.resolver = resolver
        self._cert_hold: dict[str, tuple[float, str]] = {}  # domain: (when, why) Let's Encrypt refused it for good
        # Run after the clone, before the build, with (app, release dir, log): database migrations.
        self.declared: Callable[[dict, str, ReleaseLog], dict[str, str]] | None = None  # mas.json (mas.helpers)
        self.after_live: list[Callable[[str], None]] = []  # called with the app id once a deploy is live
        self.before_build: list[Callable[[dict, str, "ReleaseLog"], None]] = []
        self.on_removed: list[Callable[[str], str | None]] = []  # (app id) -> what was done, after unregistering
        # More variables for the build and the app, under its own ones: those of its project (mas.projects).
        self.extra_env: list[Callable[[dict], dict[str, str]]] = []
        # Copies on the other servers of the cluster (mas.cluster): spread(app, sha, log) starts building
        # them and returns a function waiting for the "address:port" of those that answer.
        self.spread: Callable[[dict, str, "ReleaseLog"], Callable[[], list[str]]] | None = None
        # The source of a release deployed for another Mas (a copy): commit and clone token it gave.
        self.sources: dict[int, Any] = {}
        # Other kinds of apps (mas.stacks): deploy(app, release, log) and remove(app, purge) -> notes.
        self.mode_handlers: dict[str, Callable[[dict, dict, "ReleaseLog"], None]] = {}
        self.remove_handlers: dict[str, Callable[[dict, bool], list[str]]] = {}
        # Called once a release is over, in a thread of its own (app, release, live?): commit statuses…
        self.after_release: list[Callable[[dict, dict, bool], None]] = []
        self.github = github
        self.gitlab: Callable[[], Any] = lambda: None  # mas.gitlab.GitLab once one is connected
        self.front = None  # mas.front.Front: nginx behind Caddy or Apache when one is set
        self.find_service = find_service
        self.health_check = health_check
        self.on_change = on_change
        self._watch_rollbacks: dict[int, int] = {}  # automatic rollback → the release it undoes
        self.on_watch: Callable[[dict, str], None] | None = None  # (app, what happened) after an automatic rollback
        self.data_dir = Path(db.path).parent
        self.queue: queue.Queue[int] = queue.Queue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # -- queue -------------------------------------------------------------

    def enqueue(self, app_id: str, trigger: str, actor: str | None, sha: str | None = None,
                rollback_to: int | None = None) -> int:
        app = self.db.get_app(app_id)
        if app is None:
            raise DeployError(f"unknown app {app_id}")
        if missing := pending_env(app):
            raise PendingEnvError(app_id, missing)
        rid = self.db.create_release(app_id, trigger, actor, sha)
        if rollback_to is not None:
            target = self.db.get_release(rollback_to)
            if not target or target["app_id"] != app_id or not target["path"]:
                self.db.update_release(rid, status="failed", error="release not available", finished_at=_now())
                raise DeployError("this release is not available anymore")
            self.db.update_release(rid, sha=target["sha"], path=target["path"],
                                   message=f"Rollback to #{target['id']}: {target['message'] or ''}".strip())
        self.queue.put(rid)
        self._start_worker()
        return rid

    def redeploy_targets(self, include_frozen: bool = False) -> list[str]:
        """Apps deployed from GitHub (managed or adopted) without a deployment already waiting or running.
        Ready-made services are left out: redeploying them pulls new images and restarts them. Frozen apps
        (no deployment on push) are left out too unless ``include_frozen``."""
        busy = {"queued", "building"}
        return [a["id"] for a in self.db.list_apps() if a["mode"] in ("managed", "adopted")
                and (include_frozen or a["auto_deploy"]) and not pending_env(a)
                and not any(r["status"] in busy for r in self.db.list_releases(a["id"], 5))]

    def _start_worker(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._worker, name="mas-deploy", daemon=True)
            self._thread.start()

    def _worker(self) -> None:
        while True:
            rid = self.queue.get()
            try:
                self.run(rid)
            except Exception:
                log.exception("deployment %s crashed", rid)

    def log_path(self, app_id: str, release_id: int) -> Path:
        return self.data_dir / "logs" / app_id / f"{release_id}.log"

    def run(self, release_id: int, echo: Callable[[str], None] | None = None) -> bool:
        with self._lock, _file_lock(self.data_dir / "deploy.lock"):
            release = self.db.get_release(release_id)
            app = self.db.get_app(release["app_id"]) if release else None
            if release is None or app is None:
                return False
            path = self.log_path(app["id"], release_id)
            self.db.update_release(release_id, status="building", log_path=str(path))
            rlog = ReleaseLog(path, echo)
            try:
                if release["trigger"] == "rollback":
                    self._rollback(app, release, rlog)
                elif app["mode"] == "adopted":
                    self._adopted(app, release, rlog)
                elif app["mode"] in self.mode_handlers:
                    self.mode_handlers[app["mode"]](app, release, rlog)
                else:
                    self._managed(app, release, rlog)
                rlog.step(f"Release #{release_id} is live")
                return True
            except (DeployError, GitHubError, EnvError, ActionError) as exc:
                rlog.line(f"error: {exc}")
                self._failed(app, release_id, str(exc), rlog)
                return False
            except Exception as exc:
                log.exception("deployment %s failed", release_id)
                rlog.line(f"unexpected error: {exc!r}")
                self._failed(app, release_id, repr(exc), rlog)
                return False
            finally:
                rlog.close()
                if self.on_change:
                    self.on_change()
                if self.after_release:
                    done = self.db.get_release(release_id)
                    live = (done or {}).get("status") != "failed"
                    threading.Thread(target=self._after, args=(app, done or release, live), daemon=True,
                                     name=f"mas-after-{release_id}").start()

    def _after(self, app: dict, release: dict, live: bool) -> None:
        for hook in self.after_release:
            try:
                hook(app, release, live)
            except Exception as exc:  # noqa: BLE001 - a status that cannot be posted never fails a deploy
                log.info("after-release hook of %s: %s", app["id"], exc)

    # -- helpers -------------------------------------------------------------

    MIN_FREE = 1024 ** 3  # a clone, its node_modules and a build: under 1 GB free, a deploy would fill the disk

    def _check_room(self, path: str) -> None:
        """Refuse to start a build on an almost full disk: one that fills it halfway also breaks the live sites,
        their logs and the database, where a clear refusal breaks nothing."""
        try:
            free = shutil.disk_usage(self._r(path)).free
        except OSError:
            return
        if free < self.MIN_FREE:
            raise DeployError(f"only {free // 1024 ** 2} MB free on the disk: free some space (Health → Clean up, "
                              "or Resources → What takes room on the disk) "
                              "before deploying, a build needs at least 1 GB")

    def _failed(self, app: dict, release_id: int, error: str, rlog: ReleaseLog) -> None:
        """Marked failed and its folder removed, each whatever the other does (a full disk makes either raise):
        a release left "building" would block the app's next deploys until Mas restarts."""
        try:
            self.db.update_release(release_id, status="failed", error=error[:500], finished_at=_now())
        except Exception:  # noqa: BLE001
            log.exception("marking release %s failed", release_id)
        try:
            self._drop_failed(app, release_id, rlog)
        except Exception:  # noqa: BLE001
            log.exception("removing the folder of release %s", release_id)

    def _drop_failed(self, app: dict, release_id: int, rlog: ReleaseLog) -> None:
        """The folder of a failed build goes at once: it is never a rollback target, and a few failed builds of a
        Node app would otherwise hold gigabytes until the next success."""
        release = self.db.get_release(release_id) or {}
        path = release.get("path")
        if not path or release.get("trigger") == "rollback" or app.get("mode") != "managed":
            return
        if path == self.host.readlink(app_paths(self.config, app["id"]).current):
            return
        try:
            self.host.remove(path)
            self.db.update_release(release_id, path=None)
            rlog.line("removed the folder of this failed build")
        except OSError as exc:
            rlog.line(f"could not remove the folder of this failed build: {exc}")

    def _r(self, path: str) -> str:
        return str(self.host.real(path))

    def _tool_path(self) -> str:
        dirs = []
        for tool in ("node", "npm", "python3", "composer"):
            found = shutil.which(tool)
            if found and str(PurePosixPath(found).parent) not in dirs:
                dirs.append(str(PurePosixPath(found).parent))
        return ":".join(dirs + [BASE_PATH])

    def _unit_path(self, app_type: ServiceType, current: str) -> str:
        """PATH of the app unit: start scripts find their tools in node_modules/.bin, as under npm."""
        if app_type in (ServiceType.NEXTJS, ServiceType.NODE):
            return f"{current}/node_modules/.bin:{self._tool_path()}"
        return self._tool_path()

    def _cmd(self, rlog: ReleaseLog, argv: list[str], cwd: str | None = None, env: dict | None = None,
             user: str | None = None, timeout: float = 1800, check: bool = True) -> int:
        argv, full_env = as_user(argv, user if user and user != "root" else None,
                                 {"LANG": "C.UTF-8", "CI": "1", "HOME": "/root", **(env or {})}, self._tool_path())
        rlog.line("$ " + " ".join(argv))
        rc = self.host.stream(argv, rlog.line, cwd=cwd, env=full_env, timeout=timeout)
        if rc is None:
            raise DeployError(f"{argv[0]} not found")
        if check and rc != 0:
            raise DeployError(f"`{' '.join(argv[:6])}` exited with {rc}")
        return rc

    def app_env(self, app: dict) -> dict[str, str]:
        """The variables the app runs with: its own over the project's."""
        env_vars = decrypt_env(load_fernet(self.host, self.config.secret_key_path), app["env"])
        shared: dict[str, str] = {}
        for extra in self.extra_env:
            shared.update(extra(app))
        return {**shared, **env_vars}

    def run_job(self, app: dict, job: dict, on_line: Callable[[str], None], timeout: float) -> int | None:
        """A scheduled job (mas.jobs): its command as the app's user, in the live release, with its variables."""
        paths = app_paths(self.config, app["id"])
        if not app.get("current_release") or not self.host.exists(paths.current):
            on_line("[mas] the app has no live release yet: nothing to run the job in")
            return None
        env_vars = self.app_env(app)
        hidden = sorted(secret_values(env_vars), key=len, reverse=True)

        def emit(text: str) -> None:
            for value in hidden:
                text = text.replace(value, "***")
            on_line(text)

        env = {"LANG": "C.UTF-8", **env_vars, "HOME": self._r(paths.home), "MAS_APP": app["id"], "MAS_JOB": job["name"]}
        if app.get("port"):
            env.setdefault("PORT", str(app["port"]))
        argv, env = as_user(["sh", "-c", job["command"]], app_user(app["id"]) if self.host.euid == 0 else None,
                            env, self._tool_path())
        rc = self.host.stream(argv, emit, cwd=paths.current, env=env, timeout=timeout)
        if rc is None:
            emit("[mas] runuser or sh not found")
        return rc

    def _system(self, rlog: ReleaseLog, argv: list[str]) -> None:
        res = self.host.run(argv, timeout=120)
        if res is None or not res.ok:
            detail = (res.stderr or res.stdout).strip() if res else "not found"
            raise DeployError(f"`{' '.join(argv)}` failed: {detail}")

    def _ensure_user(self, user: str, home: str, rlog: ReleaseLog) -> None:
        res = self.host.run(["id", "-u", user])
        if res is not None and res.ok:
            return
        rlog.line(f"creating system user {user}")
        shell = next((s for s in ("/usr/sbin/nologin", "/sbin/nologin") if self.host.exists(s)), "/usr/sbin/nologin")
        cmd = ["useradd", "--system", "--user-group", "--home-dir", self._r(home), "--no-create-home",
               "--shell", shell, user]
        # mas.service has a read-only /etc: let systemd (PID 1) run useradd.
        res = self.host.run(["systemd-run", "--quiet", "--wait", "--collect", "--pipe", *cmd], timeout=60)
        if res is None or not res.ok:
            res = self.host.run(cmd, timeout=60)
        if res is None or not res.ok:
            raise DeployError(f"cannot create user {user}: {(res.stderr if res else 'useradd missing').strip()}")

    def web_group(self) -> str | None:
        """Group of nginx's workers: the ``user`` line of nginx.conf, else the usual names (www-data, nginx, http)."""
        groups: dict[str, str] = {}
        for line in (self.host.read_text("/etc/group") or "").splitlines():
            parts = line.split(":")
            if len(parts) >= 3:
                groups.setdefault(parts[0], parts[2])
        conf = self.host.read_text("/etc/nginx/nginx.conf") or ""
        m = re.search(r"(?m)^[ \t]*user[ \t]+([A-Za-z0-9_.-]+)(?:[ \t]+([A-Za-z0-9_.-]+))?[ \t]*;", conf)
        if m:
            if m.group(2):
                return m.group(2) if m.group(2) in groups else None
            for line in (self.host.read_text("/etc/passwd") or "").splitlines():
                parts = line.split(":")
                if len(parts) >= 4 and parts[0] == m.group(1):
                    return next((name for name, gid in groups.items() if gid == parts[3]), None)
            return None
        return next((name for name in ("www-data", "nginx", "http", "www") if name in groups), None)

    def web_user(self) -> str | None:
        """User of nginx's workers: the ``user`` line of nginx.conf, else the usual names."""
        users = {line.split(":")[0] for line in (self.host.read_text("/etc/passwd") or "").splitlines() if ":" in line}
        conf = self.host.read_text("/etc/nginx/nginx.conf") or ""
        m = re.search(r"(?m)^[ \t]*user[ \t]+([A-Za-z0-9_.-]+)", conf)
        if m:
            return m.group(1) if m.group(1) in users else None
        return next((name for name in ("www-data", "nginx", "http", "wwwrun") if name in users), None)

    def _close_releases(self, app: dict, app_type: ServiceType, paths: AppPaths, user: str, rlog: ReleaseLog) -> None:
        """Releases readable by the app alone (0750), and by nginx's group only where nginx serves their files (a static
        site, PHP, a Next.js static export): builds run with the app's secrets, and another app of the server, or
        anything running as nginx's user (an adopted site, a PHP site of the shared pool), must not read what they
        left (a Next.js build, a config file). An app nginx only proxies to needs no group. A PHP app gets a PHP-FPM
        pool of its own (mas.phpfpm); where the server's layout is unknown it keeps the shared pool, which runs as its
        own user, and its releases stay open (0755)."""
        php_alone = app_type != ServiceType.PHP or (phpfpm.layout(self.host) is not None and self.web_user())
        group = self.web_group() if php_alone else None
        for rel in self.host.listdir(paths.releases):
            if rel.startswith("."):
                continue
            path = self._r(f"{paths.releases}/{rel}")
            if not php_alone:
                self._system(rlog, ["chmod", "755", path])
                continue
            served = app_type in (ServiceType.STATIC, ServiceType.PHP) \
                or self._static_export(app, app_type, f"{paths.releases}/{rel}") is not None
            if served and not group:  # nginx's group unknown: it must still read the files it serves
                self._system(rlog, ["chmod", "755", path])
                continue
            self._system(rlog, ["chown", "-h", f"{user}:{group if served else user}", path])
            self._system(rlog, ["chmod", "750", path])
        for problem in selinux.relabel(self.host, self._r(paths.releases)):  # files built or moved in elsewhere
            rlog.line(f"SELinux: {problem}")

    CLOSED_KEY = "releases:closed:v2"

    def close_existing_releases(self) -> int:
        """Once, at startup: releases of apps deployed before nginx's group was kept for the apps whose files it
        serves are closed now, without waiting for their next deploy. Returns how many apps were done."""
        if self.db.get_setting(self.CLOSED_KEY):
            return 0
        done = 0
        rlog = ReleaseLog(Path(self.db.path).parent / "logs" / "releases.log")
        try:
            for app in self.db.list_apps():
                if app["mode"] != "managed" or ServiceType(app["type"]) not in PROXY_TYPES:
                    continue
                paths = app_paths(self.config, app["id"])
                if not self.host.is_dir(paths.releases):
                    continue
                try:
                    self._close_releases(app, ServiceType(app["type"]), paths, app_user(app["id"]), rlog)
                    done += 1
                except DeployError as exc:
                    rlog.line(f"{app['id']}: {exc}")
        finally:
            rlog.close()
        self.db.set_setting(self.CLOSED_KEY, "1")
        return done

    def persistent_dirs(self, app_id: str) -> list[str]:
        try:
            raw = json.loads(self.db.get_setting(PERSIST_SETTING.format(app_id)) or "[]")
            return check_persistent(raw)
        except (ValueError, DeployError):
            return []

    def _link_persistent(self, app: dict, app_type: ServiceType, paths: AppPaths, rel: str, user: str,
                         rlog: ReleaseLog) -> None:
        """Each kept folder lives in <app>/shared/ and the release gets a link to it. The first time, what the
        repository has there becomes its starting content. The folders above it in shared/ are root's: the app's
        user owns the kept folder itself only, so nothing it writes can send root elsewhere."""
        dirs = self.persistent_dirs(app["id"])
        if not dirs:
            return
        rlog.step("Kept folders")
        served = app_type in (ServiceType.STATIC, ServiceType.PHP)
        group = (self.web_group() or user) if served else user
        inside = os.path.realpath(self._r(rel))
        root = f"{paths.base}/shared"
        for d in dirs:
            kept, here = f"{root}/{d}", f"{rel}/{d}"
            parent = os.path.realpath(self._r(str(PurePosixPath(here).parent)))
            if parent != inside and not parent.startswith(inside + os.sep):
                raise DeployError(f"kept folder {d}: the repository makes it lead outside the release (a symlink?)")
            self.root_folders(root, PurePosixPath(d).parts[:-1])
            real_kept = Path(self._r(kept))
            if real_kept.is_symlink():
                raise DeployError(f"kept folder {d}: {kept} is a link, not a folder: check it")
            first_time = not real_kept.exists()
            # The release is the app user's, and its running processes (the live release) may change it meanwhile:
            # the link is made through the folders' descriptors, never by path (mas.host.link_beneath). The link
            # belongs to the app's user: nginx follows a link of the release only when it has the owner of its
            # target (disable_symlinks if_not_owner). The repository's copy goes; the first time it is the start.
            try:
                done = self.host.link_beneath(rel, here, kept, self.host.user_ids(user),
                                              keep_into=kept if first_time else None)
            except OSError as exc:
                raise DeployError(f"kept folder {d}: a folder on its way in the release is a link, or cannot be "
                                  f"made ({exc.strerror or exc})") from exc
            if done == "moved":
                rlog.line(f"{d}: kept from now on, starting with what the repository has there")
            elif first_time:
                self.host.makedirs(kept, 0o750)
                rlog.line(f"{d}: kept from now on (empty)")
            self._system(rlog, ["chown", "-h", f"{user}:{group}", self._r(kept)])
            self._system(rlog, ["chmod", "750", self._r(kept)])
            rlog.line(f"{d} → {kept}")
            if app_type == ServiceType.PHP:  # PHP-FPM writes the uploads there
                for problem in selinux.writable(self.host, self._r(kept)):
                    rlog.line(f"SELinux: {problem}")
        for problem in selinux.relabel(self.host, self._r(root)):
            rlog.line(f"SELinux: {problem}")

    def root_folders(self, root: str, parts: tuple[str, ...]) -> None:
        """root (shared/) and the folders parts under it: made if missing, root's, 755 (open to nginx; mas.service
        has UMask=0077). Opened one by one from root without following a link, and changed through their
        descriptor: a folder the app owned before (an earlier kept folder) cannot lead root's chown elsewhere."""
        self._mkdir_public(root)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        fds = [os.open(self._r(root), flags)]
        try:
            for part in ("", *parts):
                if part:
                    try:
                        os.mkdir(part, 0o755, dir_fd=fds[-1])
                    except FileExistsError:
                        pass
                    try:
                        fds.append(os.open(part, flags, dir_fd=fds[-1]))
                    except OSError as exc:
                        raise DeployError(f"{root}/{'/'.join(parts)}: {part} is a link or not a folder ({exc.strerror})") from None
                if self.host.euid == 0:
                    os.fchown(fds[-1], 0, 0)
                os.fchmod(fds[-1], 0o755)
        finally:
            for fd in fds:
                os.close(fd)

    def _mkdir_public(self, path: str) -> None:
        self.host.makedirs(path)
        self.host.run(["chmod", "755", self._r(path)])

    def _package_scripts(self, rel: str) -> dict:
        try:
            return json.loads(self.host.read_text(f"{rel}/package.json", follow=False) or "{}").get("scripts", {}) or {}
        except ValueError:
            return {}

    def _build(self, app: dict, app_type: ServiceType, workdir: str, user: str, env: dict, rlog: ReleaseLog) -> None:
        if app.get("build_command"):
            self._cmd(rlog, ["sh", "-c", app["build_command"]], cwd=workdir, env=env, user=user)
            return
        files = set(self.host.listdir(workdir))
        if app_type in (ServiceType.NEXTJS, ServiceType.NODE) or (
            app_type == ServiceType.STATIC and "package.json" in files
        ):
            install = ["npm", "ci"] if "package-lock.json" in files else ["npm", "install"]
            self._cmd(rlog, [*install, "--no-audit", "--no-fund"], cwd=workdir, env=env, user=user)
            if "build" in self._package_scripts(workdir):
                self._cmd(rlog, ["npm", "run", "build"], cwd=workdir, env=env, user=user)
            if app_type == ServiceType.NEXTJS and self.host.exists(f"{workdir}/.next/standalone/server.js"):
                # output: "standalone": a small server with only the files it needs. It does not copy the static
                # files and public/ itself (Next leaves that to a CDN): done here, then it starts instead of next start.
                rlog.line("standalone build: copying .next/static and public/ next to its server")
                self._cmd(rlog, ["mkdir", "-p", ".next/standalone/.next"], cwd=workdir, env=env, user=user)
                self._cmd(rlog, ["cp", "-a", ".next/static", ".next/standalone/.next/"], cwd=workdir, env=env, user=user)
                if self.host.exists(f"{workdir}/public"):
                    self._cmd(rlog, ["cp", "-a", "public", ".next/standalone/"], cwd=workdir, env=env, user=user)
        elif app_type == ServiceType.PYTHON:
            self._cmd(rlog, ["python3", "-m", "venv", ".venv"], cwd=workdir, env=env, user=user)
            if "requirements.txt" in files:
                self._cmd(rlog, [".venv/bin/pip", "install", "-r", "requirements.txt"], cwd=workdir, env=env, user=user)
            elif "pyproject.toml" in files:
                self._cmd(rlog, [".venv/bin/pip", "install", "."], cwd=workdir, env=env, user=user)
        elif app_type == ServiceType.PHP and "composer.json" in files and shutil.which("composer"):
            self._cmd(rlog, ["composer", "install", "--no-dev", "--no-interaction", "--optimize-autoloader"],
                      cwd=workdir, env=env, user=user)
        else:
            rlog.line("nothing to build")

    def _exec_start(self, app: dict, app_type: ServiceType, current: str, release: str | None = None,
                    shell: bool = False) -> str:
        """The command starting the app: a systemd ExecStart value, or with ``shell`` a plain shell command
        (OpenRC runs it with /bin/sh -c "exec …")."""
        quote = (lambda c: c) if shell else templates.systemd_quote
        if app.get("start_command"):
            return quote(app["start_command"])
        if app_type == ServiceType.NEXTJS and self.host.exists(f"{release or current}/.next/standalone/server.js"):
            # about half the memory of next start: no full node_modules loaded (HOSTNAME and PORT come from the unit)
            return f"{shutil.which('node') or '/usr/bin/node'} {current}/.next/standalone/server.js"
        if app_type == ServiceType.NEXTJS:
            return f"{current}/node_modules/.bin/next start -H {app.get('bind') or '127.0.0.1'} -p {app['port']}"
        if app_type == ServiceType.NODE:
            # The start script itself: `npm start` keeps an npm process (~60 MB) around the app.
            scripts = self._package_scripts(release or current)
            start = scripts.get("start")
            if (isinstance(start, str) and start.strip() and not CONTROL_RE.search(start)
                    and not scripts.get("prestart") and not scripts.get("poststart")):
                return quote(start.strip())
            if release and not start and not self.host.exists(f"{release}/server.js"):
                raise DeployError("nothing to start: package.json has no start script (and there is no server.js). "
                                  "A site that only builds pages is a static app: set the type to static and the "
                                  "folder to serve (dist, build…) in the app settings")
            return f"{shutil.which('npm') or '/usr/bin/npm'} start"
        raise DeployError("a start command is required for python apps (e.g. .venv/bin/uvicorn main:app "
                          "--host 127.0.0.1 --port $PORT)")

    def _static_export(self, app: dict, app_type: ServiceType, rel: str) -> dict | None:
        """A Next.js build with ``output: 'export'`` has no server (``next start`` refuses to run):
        serve its ``out/`` folder with nginx instead. Returns the app as a static site, or None."""
        if app_type != ServiceType.NEXTJS or app.get("start_command"):
            return None
        if not self.host.exists(f"{rel}/out/index.html"):
            return None
        return {**app, "root_dir": "out"}

    def _drop_units(self, app: dict, rlog: ReleaseLog) -> None:
        """Units left by a former type (the app was node, it is static now): stopped and removed."""
        init = self.host.init_system
        paths = [unit_path(app["id"], init), *extra_unit_paths(self.host, app["id"], init)]
        for path in [p for p in paths if self.host.exists(p)]:
            unit = unit_of(path, init)
            self.host.run(["systemctl", "disable", "--now", unit], timeout=120)
            self.host.backup(path)
            self._remove_unit(path)
            rlog.line(f"removed {unit} (nothing to run for a {app['type']} app)")
            self.host.run(["systemctl", "daemon-reload"])

    def _stop_unit(self, app: dict, rlog: ReleaseLog) -> None:
        for unit, _ in app_instances(app):
            if self.host.exists(unit_file(unit, self.host.init_system)):
                rlog.line(f"stopping {unit} (not needed for a static site)")
                self.host.run(["systemctl", "disable", "--now", unit], timeout=120)

    def _restart_instances(self, app: dict, rlog: ReleaseLog | None = None) -> None:
        for unit, _ in app_instances(app):
            if rlog is None:
                self.host.run(["systemctl", "restart", unit], timeout=120)
            else:
                self._system(rlog, ["systemctl", "restart", unit])

    def _remove_extra_units(self, app_id: str, keep: set[str], rlog: ReleaseLog | None) -> list[str]:
        """Units of instances that are not configured anymore (scaled down)."""
        removed = []
        init = self.host.init_system
        for path in extra_unit_paths(self.host, app_id, init):
            unit = unit_of(path, init)
            if unit in keep:
                continue
            self.host.run(["systemctl", "disable", "--now", unit], timeout=120)
            self.host.backup(path)
            self._remove_unit(path)
            removed.append(unit)
            if rlog:
                rlog.line(f"removed {unit} (scaled down)")
        return removed

    def _install_unit(self, app: dict, app_type: ServiceType, paths: AppPaths, env: dict, rlog: ReleaseLog,
                      workdir: str | None = None) -> None:
        self.host.makedirs(ENV_DIR, mode=0o700)
        self.host.write_text(env_file(app["id"]), systemd_env_file(env), mode=0o600)
        if self.host.init_system != "systemd":
            self.host.write_text(shell_env_path(app["id"]), shell_env_file(env), mode=0o600)
        instances = app_instances(app)
        changed = self._write_units(app, app_type, paths, workdir, rlog)
        if changed:
            self._system(rlog, ["systemctl", "daemon-reload"])
            for unit, _ in instances:  # one at a time: rc-update takes a single service
                self._system(rlog, ["systemctl", "enable", unit])
        # One instance at a time: nginx sends the traffic to the others meanwhile.
        for i, (unit, port) in enumerate(instances):
            rlog.step(f"Restarting {unit}" + (f" ({i + 1}/{len(instances)})" if len(instances) > 1 else ""))
            self._system(rlog, ["systemctl", "restart", unit])
            if len(instances) > 1:  # stop the rollout at the first instance that does not come back
                self._health(app, app_type, workdir or paths.current, rlog, port=port)

    def _write_units(self, app: dict, app_type: ServiceType, paths: AppPaths, workdir: str | None,
                     rlog: ReleaseLog) -> bool:
        """The unit file of every instance (and none for instances not configured anymore)."""
        instances = app_instances(app)
        init = self.host.init_system
        if init in INIT_SCRIPTS:
            self._tidy_init_d(app["id"], rlog)
        changed = bool(self._remove_extra_units(app["id"], {u for u, _ in instances}, rlog))
        for unit, port in instances:
            one = {**app, "port": port}
            bind = app.get("bind") or "127.0.0.1"
            memory = app_resources(app).get("memory_mb")
            node = app_type in (ServiceType.NODE, ServiceType.NEXTJS)
            if init == "openrc":
                self.host.makedirs("/var/log/mas", mode=0o755)
                content = templates.openrc_unit(
                    app["id"], app["repo"], app_user(app["id"]), paths.current, shell_env_path(app["id"]), port,
                    self._unit_path(app_type, paths.current),
                    self._exec_start(one, app_type, paths.current, workdir, shell=True), app_log(unit), bind,
                    memory, node, self._openrc_no_new_privs())
            elif init == "sysvinit":
                self.host.makedirs("/var/log/mas", mode=0o755)
                content = templates.sysv_unit(
                    unit.removesuffix(".service"), app["id"], app["repo"], app_user(app["id"]), paths.current,
                    shell_env_path(app["id"]), port, self._unit_path(app_type, paths.current),
                    self._exec_start(one, app_type, paths.current, workdir, shell=True), app_log(unit), bind,
                    memory, node)
            elif init in ("runit", "dinit"):
                self.host.makedirs("/var/log/mas", mode=0o755)
                run = templates.runit_unit(
                    app["id"], app["repo"], app_user(app["id"]), paths.current, shell_env_path(app["id"]), port,
                    self._unit_path(app_type, paths.current),
                    self._exec_start(one, app_type, paths.current, workdir, shell=True), app_log(unit), bind,
                    memory, node, init=init, instance=unit.removesuffix(".service"))
                if init == "runit":
                    self.host.makedirs(unit_holder(unit_file(unit, init), init), mode=0o755)
                    content = run
                else:  # the service file names its run script, kept in /etc/mas/dinit
                    [script] = unit_companions(unit_file(unit, init), init)
                    self.host.makedirs(DINIT_RUN, mode=0o700)
                    if self.host.read_text(script, follow=False) != run:
                        rlog.line(f"writing {script}")
                        self.host.backup(script)
                        self.host.write_text(script, run, mode=0o700)
                        changed = True
                    content = templates.dinit_service(app["id"], app["repo"], script)
            else:
                content = templates.unit(
                    app["id"], app["repo"], app_user(app["id"]), paths.current, env_file(app["id"]),
                    port, self._unit_path(app_type, paths.current),
                    self._exec_start(one, app_type, paths.current, workdir), bind, memory, node,
                )
            path = unit_file(unit, init)
            if init == "runit":
                control = f"{unit_holder(path, init)}/control/t"
                if self.host.read_text(control, follow=False) != templates.RUNIT_CONTROL_TERM:
                    self.host.makedirs(f"{unit_holder(path, init)}/control", mode=0o755)
                    self.host.write_text(control, templates.RUNIT_CONTROL_TERM, mode=0o755)
            if self.host.read_text(path) != content:
                rlog.line(f"writing {path}")
                self.host.backup(path)
                self.host.write_text(path, content, mode=0o644 if init == "systemd" else 0o755)
                changed = True
        return changed

    def apply_resources(self, app_id: str, rlog: ReleaseLog) -> None:
        """New memory limit or sleep setting: rewrite the units and the nginx site of the live release
        and restart the instances one by one, without a rebuild."""
        with self._lock:
            app = self.db.get_app(app_id)
            app_type = ServiceType(app["type"])
            paths = app_paths(self.config, app_id)
            if app["mode"] != "managed" or app_type not in PROXY_TYPES or not self.host.exists(paths.current):
                return  # applied at the first deploy
            if self._write_units(app, app_type, paths, None, rlog):
                self._system(rlog, ["systemctl", "daemon-reload"])
                if self.db.get_setting(f"asleep:{app_id}") != "1":
                    for unit, port in app_instances(app):
                        self._system(rlog, ["systemctl", "restart", unit])
                        self._health(app, app_type, paths.current, rlog, port=port)
            if app["domain"]:
                self._install_vhost(app, app_type, paths, rlog)

    def scale(self, app_id: str, count: int, rlog: ReleaseLog) -> int:
        """Run ``count`` instances of the live release, without a rebuild: new instances are started and
        checked before nginx sends them requests; removed ones leave nginx before they stop."""
        with self._lock:
            app = self.db.get_app(app_id)
            app_type = ServiceType(app["type"])
            paths = app_paths(self.config, app_id)
            if app["mode"] != "managed" or app_type not in PROXY_TYPES or not self.host.exists(paths.current):
                raise DeployError("only a deployed Node.js, Next.js or Python app can scale")
            before = app_instances(app)
            count = max(1, min(MAX_INSTANCES, count))
            if count == len(before):
                return count
            extra = [p for _, p in before][1:count]
            if count > len(before):
                used = used_ports(self.host, self.db)
                free = [p for p in range(self.config.port_min, self.config.port_max + 1) if p not in used]
                extra += free[:count - len(before)]
            self.db.update_app(app_id, extra_ports=json.dumps(extra))
            app = self.db.get_app(app_id)
            after = app_instances(app)
            if len(after) > len(before):
                rlog.step(f"Scaling {app_id} up: {len(before)} → {len(after)} instances")
                self._write_units(app, app_type, paths, None, rlog)
                self._system(rlog, ["systemctl", "daemon-reload"])
                added = [(u, p) for u, p in after if (u, p) not in before]
                self._system(rlog, ["systemctl", "enable", "--now", *(u for u, _ in added)])
                for _, port in added:
                    self._health(app, app_type, paths.current, rlog, port=port)
                if app["domain"]:
                    self._install_vhost(app, app_type, paths, rlog)
            else:
                rlog.step(f"Scaling {app_id} down: {len(before)} → {len(after)} instances")
                if app["domain"]:
                    self._install_vhost(app, app_type, paths, rlog)  # nginx stops sending them requests first
                self._write_units(app, app_type, paths, None, rlog)  # stops and removes the others
                self._system(rlog, ["systemctl", "daemon-reload"])
            return len(after)

    def _tidy_init_d(self, app_id: str, rlog: ReleaseLog) -> None:
        """Copies of the app's scripts that an older Mas left in /etc/init.d (each one more service there) move to
        /etc/mas/backups/init.d, not executable."""
        for path in self.host.glob(f"/etc/init.d/mas-app-{app_id}*.mas-bak-*"):
            name = PurePosixPath(path).name
            if not re.fullmatch(rf"mas-app-{re.escape(app_id)}(\.\d+)?\.mas-bak-[\d.a-z-]+", name):
                continue
            content = self.host.read_text(path, follow=False)
            if content is None:
                continue
            self.host.makedirs(BACKUP_ELSEWHERE["/etc/init.d"], mode=0o700)
            self.host.write_text(f"{BACKUP_ELSEWHERE['/etc/init.d']}/{name}", content, mode=0o600)
            self.host.remove(path)
            rlog.line(f"moved /etc/init.d/{name} to {BACKUP_ELSEWHERE['/etc/init.d']} (a copy is no service)")

    def _remove_unit(self, path: str) -> None:
        """The service file of an instance (or its runit folder), what goes with it, and its boot links."""
        init = self.host.init_system
        self.host.remove(unit_holder(path, init))
        for extra in unit_companions(path, init):
            self.host.backup(extra)
            self.host.remove(extra)
        self._forget_boot_links(path)

    def _forget_boot_links(self, path: str) -> None:
        """sysvinit: update-rc.d disable leaves the links of /etc/rc?.d (as stop links); once the script is gone they
        go too, so a later app of the same name starts from a clean state."""
        if self.host.init_system == "sysvinit":
            self.host.run(["update-rc.d", PurePosixPath(path).name, "remove"], timeout=60)
        if self.host.init_system == "dinit":  # dinit would fail to load boot with a link to a missing service
            link = f"{DINIT_D}/boot.d/{PurePosixPath(path).name}"
            if self.host.is_symlink(link):
                self.host.remove(link)
            # a stopped service stays loaded in dinit (dinitctl list) after its file is gone: forgotten too
            self.host.run(["dinitctl", "--quiet", "unload", PurePosixPath(path).name], timeout=60)

    def _can_supervise(self) -> bool:
        init = self.host.init_system
        if init == "sysvinit":  # the init scripts of the apps start their loop with it (dpkg's, as on Devuan)
            return any(self.host.exists(p) for p in ("/sbin/start-stop-daemon", "/usr/sbin/start-stop-daemon"))
        if init == "dinit":  # dinit keeps the app running, setpriv runs it as its user
            return any(self.host.exists(f"{d}/setpriv") for d in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"))
        if init == "runit":  # runsv keeps the app running, chpst runs it as its user
            return all(any(self.host.exists(f"{d}/{b}") for d in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"))
                       for b in ("sv", "chpst"))
        return init in ("systemd", "openrc")

    def _openrc_no_new_privs(self) -> bool:
        """OpenRC passes no_new_privs to supervise-daemon only in recent versions: an older one would refuse the
        option and never start the app, so it is set only where the helper script knows it."""
        for path in ("/usr/libexec/rc/sh/supervise-daemon.sh", "/lib/rc/sh/supervise-daemon.sh"):
            if "no_new_privs" in (self.host.read_text(path) or ""):
                return True
        return False

    def _ids(self, user: str) -> tuple[int, int]:
        ids = self.host.user_ids(user)
        if ids is None:
            raise DeployError(f"unknown user {user}")
        return ids

    def _php_pool(self, app: dict, paths: AppPaths, user: str, rlog: ReleaseLog, env: dict | None = None) -> None:
        """The app's own PHP-FPM pool, as its user (mas.phpfpm); the shared pool where the layout is unknown."""
        lay = phpfpm.layout(self.host)
        web_user, web_group = self.web_user(), self.web_group()
        if lay is None or not web_user or not web_group:
            rlog.line("warning: PHP-FPM: shared pool of the server (its pool folder or nginx's user is unknown here): "
                      "this site's PHP runs as the server's PHP user, which can read the files of the other sites")
            return
        # The app's user owns .home and can put a link there in place of anything: root never follows one
        # (chown -h changes the link itself; a link left in place of the sessions folder is replaced by a folder).
        uid, gid = self._ids(user)
        sessions = f"{paths.home}/php-sessions"
        tmp = f"{paths.home}/php-tmp"  # uploads and temporary files: the app's own, not the shared /tmp
        env_file = f"{paths.home}/.mas-env.php"  # the app's variables, readable by its user only
        try:
            self.host.give(paths.home, "php-sessions", uid, gid)
            self.host.give(paths.home, "php-tmp", uid, gid)
            self.host.give(paths.home, ".mas-env.php", uid, gid, phpfpm.env_script(env or {}).encode(), mode=0o600)
        except OSError as exc:
            raise DeployError(f"PHP-FPM: cannot prepare {paths.home}: {exc}") from None
        for problem in selinux.writable(self.host, self._r(paths.home)):  # PHP-FPM writes its sessions there
            rlog.line(f"SELinux: {problem}")
        content = phpfpm.pool_conf(app["id"], user, web_user, web_group, self._r(sessions),
                                   env_file=self._r(env_file), base=self._r(paths.base), tmp=self._r(tmp))
        try:
            phpfpm.apply(self.host, app["id"], content)
        except phpfpm.FpmError as exc:
            raise DeployError(str(exc)) from None
        rlog.line(f"PHP-FPM: pool mas-{app['id']} as {user} ({phpfpm.pool_file(lay, app['id'])})")
        socket = phpfpm.socket_path(app["id"])
        for _ in range(20):  # the reload creates the socket
            if self.host.exists(socket):
                break
            time.sleep(0.25)

    def _fpm_socket(self) -> str:
        # Debian/Ubuntu: /run/php/php8.2-fpm.sock; Fedora/RHEL: /run/php-fpm/www.sock; openSUSE, Arch: php-fpm.sock
        sockets = sorted(self.host.glob("/run/php/php*-fpm.sock")) or sorted(
            self.host.glob("/run/php-fpm/*.sock") + self.host.glob("/run/php-fpm.sock") + self.host.glob("/run/php*-fpm/*.sock")
            + self.host.glob("/var/opt/remi/php*/run/php-fpm/*.sock"))
        if not sockets:
            raise DeployError("no PHP-FPM socket found (install php-fpm and start it)")
        return sockets[-1]

    def _ensure_pages(self) -> None:
        """Status pages served by nginx (deploying / unavailable); readable by its user (www-data, nginx, http…)."""
        self._mkdir_public(self.config.pages_dir)
        mime = templates.mas_mime(self.host.read_text("/etc/nginx/mime.types") or "")
        if mime is None:
            if self.host.exists(templates.MIME_PATH):
                self.host.remove(templates.MIME_PATH)  # the distribution has them now
        elif self.host.read_text(templates.MIME_PATH) != mime:
            self.host.write_text(templates.MIME_PATH, mime, mode=0o644)
        for name in templates.STATUS_PAGES:
            path = f"{self.config.pages_dir}/{name}.html"
            content = templates.status_page(name)
            if self.host.read_text(path) != content:
                self.host.write_text(path, content, mode=0o644)

    def _vhost_body(self, app: dict, app_type: ServiceType, paths: AppPaths, page: str | None = None) -> str:
        body = self._vhost_content(app, app_type, paths, page)
        access = preview_access(self.db, app)
        if access is not None:  # a preview: only the addresses its owner allowed (this server included)
            body = templates.restrict(body, ["127.0.0.1", "::1", *access])
        return body

    def refresh_vhost(self, app_id: str) -> bool:
        """Write the nginx site of an app again (after a change of its access rules). False if not live yet."""
        app = self.db.get_app(app_id)
        if not app or app["mode"] != "managed" or not app.get("current_release") or not app.get("domain"):
            return False
        rlog = ReleaseLog(Path(self.db.path).parent / "logs" / "nginx.log")
        try:
            self._install_vhost(app, ServiceType(app["type"]), app_paths(self.config, app_id), rlog)
        finally:
            rlog.close()
        return True

    def _vhost_content(self, app: dict, app_type: ServiceType, paths: AppPaths, page: str | None = None) -> str:
        if page:
            return templates.placeholder_body(self.config.pages_dir, page)
        root = paths.current + (f"/{app['root_dir'].strip('/')}" if app.get("root_dir") else "")
        if app_type in PROXY_TYPES:
            balanced = len(self._upstream_servers(app)) > 1
            sleeps = bool(app_resources(app).get("sleep_after_min"))
            return templates.proxy_body(app["port"], self.config.pages_dir,
                                        templates.upstream_name(app["id"]) if balanced else None, app["id"],
                                        self.config.port if sleeps else None)
        if app_type == ServiceType.PHP:
            socket = phpfpm.socket_path(app["id"]) if phpfpm.has_pool(self.host, app["id"]) else self._fpm_socket()
            return templates.php_body(root, socket, paths.current)
        return templates.static_body(root, paths.current)

    def _nginx_apply(self, rlog: ReleaseLog, path: str, content: str, link: str | None) -> None:
        """Write a config file, test, reload; restore the previous state if the test fails."""
        old = self.host.read_text(path)
        if old == content and (link is None or self.host.exists(link)):
            return
        backup = self.host.backup(path)
        self.host.write_text(path, content)
        created_link = False
        if link and not self.host.exists(link):
            self.host.symlink_atomic(path, link)
            created_link = True
        test = self.host.run(["nginx", "-t"], timeout=60)
        if test is None or not test.ok:
            if backup:
                self.host.write_text(path, self.host.read_text(backup) or "")
            else:
                self.host.remove(path)
            if created_link:
                self.host.remove(link)
            detail = (test.stderr if test else "nginx not found").strip()
            raise DeployError(f"nginx -t failed, previous configuration restored:\n{detail}")
        rlog.line(f"wrote {path} (nginx -t ok)")
        self._system(rlog, ["systemctl", "reload", "nginx"])

    def place_confd_in_http(self, rlog: ReleaseLog) -> bool:
        """conf.d layouts: nginx.conf must read conf.d inside http {}. Alpine reads it at the top level (its snippets
        move to main.d, like deploy/install.sh does) or has none; Arch does not include it. nginx.conf and the
        snippets are restored if nginx -t refuses the change."""
        if LAYOUT["debian"]:
            return False
        conf = self.host.read_text(NGINX_CONF)
        fixed = confd_in_http(conf) if conf else None
        if fixed is None:
            return False
        top_level = _TOP_CONFD.search(conf) is not None
        backup = self.host.backup(NGINX_CONF)
        self.host.makedirs("/etc/nginx/conf.d")
        moved = []
        if top_level:
            self.host.makedirs(MAIN_D)
            for path in sorted(self.host.glob("/etc/nginx/conf.d/*.conf")):
                name = PurePosixPath(path).name
                if _ours(name) or not self.host.is_file(path):
                    continue
                target = f"{MAIN_D}/{name}"
                if self.host.exists(target):
                    continue  # never overwrite: left in conf.d, nginx -t says whether it belongs in http {}
                self.host.rename(path, target)
                moved.append((path, target))
        self.host.write_text(NGINX_CONF, fixed)
        test = self.host.run(["nginx", "-t"], timeout=60)
        if test is None or not test.ok:
            self.host.write_text(NGINX_CONF, conf)
            for path, target in moved:
                self.host.rename(target, path)
            detail = (test.stderr if test else "nginx not found").strip()
            if top_level:  # Mas's maps and sites cannot work while conf.d is read outside http {}
                raise DeployError(f"nginx.conf reads conf.d outside http {{}}; moving it inside failed, "
                                  f"nginx.conf restored:\n{detail}")
            # conf.d may be included from another file of the configuration: leave nginx.conf as it was
            rlog.line(f"nginx.conf: including conf.d in http {{}} was refused by nginx -t, left as it was: {detail}")
            return False
        what = f"its top-level snippets moved to {MAIN_D} ({len(moved)} file(s))" if top_level else "it was not read"
        rlog.line(f"nginx.conf: conf.d is now read inside http {{}}, {what}; previous nginx.conf kept as {backup}")
        self._system(rlog, ["systemctl", "reload", "nginx"])
        return True

    def apply_maps(self, rlog: ReleaseLog) -> None:
        """conf.d/00-mas-maps.conf up to date; the former mas-maps.conf (read after the sites) goes away."""
        self.place_confd_in_http(rlog)
        old = self.host.exists(OLD_UPGRADE_MAP_PATH)
        if not old and self.host.read_text(UPGRADE_MAP_PATH) == templates.UPGRADE_MAP:
            return
        backup = None
        if old:
            backup = self.host.backup(OLD_UPGRADE_MAP_PATH)
            self.host.remove(OLD_UPGRADE_MAP_PATH)
            rlog.line(f"moved {OLD_UPGRADE_MAP_PATH} to {UPGRADE_MAP_PATH} (read before the sites)")
        try:
            if self.host.read_text(UPGRADE_MAP_PATH) == templates.UPGRADE_MAP:
                self.host.remove(UPGRADE_MAP_PATH)  # written again below, so nginx is tested and reloaded
            self._nginx_apply(rlog, UPGRADE_MAP_PATH, templates.UPGRADE_MAP, None)
        except DeployError:
            if backup:
                self.host.write_text(OLD_UPGRADE_MAP_PATH, self.host.read_text(backup) or "")
            raise

    def ensure_nginx_maps(self) -> bool:
        """conf.d/00-mas-maps.conf up to date (websocket map, log formats, the per-site log of the sites
        without one). Restored if nginx -t refuses it."""
        if (LAYOUT["debian"] and not self.host.is_dir("/etc/nginx/conf.d")) or (
                self.host.read_text(UPGRADE_MAP_PATH) == templates.UPGRADE_MAP
                and not self.host.exists(OLD_UPGRADE_MAP_PATH)
                and confd_in_http(self.host.read_text(NGINX_CONF) or "") is None):
            return False
        rlog = ReleaseLog(Path(self.db.path).parent / "logs" / "nginx.log")
        try:
            self.apply_maps(rlog)
        finally:
            rlog.close()
        return True

    def ensure_default_tls(self) -> bool:
        """A default HTTPS server that refuses unknown names (templates.default_tls). Only where nginx already holds
        443 (a new listen could collide with another program, and nginx -t does not bind), no other default server
        is there, and nginx is not behind Caddy / Apache. Restored if nginx -t refuses it."""
        path = templates.DEFAULT_TLS_PATH
        if not self.host.is_dir("/etc/nginx/conf.d"):
            return False
        if self.behind():
            if self.host.exists(path):
                self.host.remove(path)  # Caddy / Apache answer on 443 now
                rlog = ReleaseLog(Path(self.db.path).parent / "logs" / "nginx.log")
                try:
                    self._system(rlog, ["systemctl", "reload", "nginx"])
                finally:
                    rlog.close()
                return True
            return False
        version = self.host.run(["nginx", "-v"], timeout=10)
        found = templates.nginx_version((version.stderr + version.stdout) if version is not None else "")
        if found is None or found < (1, 19, 4):  # ssl_reject_handshake
            return False
        dump = self.host.run(["nginx", "-T"], timeout=60)
        if dump is None or not dump.ok:
            return False
        text = re.sub(r"(?ms)^# configuration file " + re.escape(path) + r":\n.*?(?=^# configuration file |\Z)", "",
                      dump.stdout)  # leave our own file out
        text = re.sub(r"#[^\n]*", "", text)  # comments (Debian's default site lists a commented default_server)
        if re.search(r"\blisten\s+[^;]*\b443\b[^;]*\bdefault_server", text):
            return False  # someone else's default server: theirs stays
        v4 = bool(re.search(r"\blisten\s+(?:[0-9.]+:|\*:)?443\b", text))
        v6 = bool(re.search(r"\blisten\s+\[::\]:443\b", text))
        if not v4 and not v6:
            return False
        # HTTP/3: the module (Debian 13, Fedora, Alpine... not Debian 12 or Ubuntu 24.04's 1.22 / 1.24), and no other
        # site holding the QUIC socket with reuseport already (nginx refuses a second one on the same address).
        quic = found >= (1, 25, 0) and not re.search(r"\blisten\s+[^;]*\bquic\b[^;]*\breuseport", text) \
            and "--with-http_v3_module" in self._nginx_build()
        content = templates.default_tls(v4, v6, quic)
        if self.host.read_text(path) == content:
            return False
        rlog = ReleaseLog(Path(self.db.path).parent / "logs" / "nginx.log")
        try:
            self._nginx_apply(rlog, path, content, None)
        except DeployError:
            return False
        finally:
            rlog.close()
        return True

    def _nginx_build(self) -> str:
        res = self.host.run(["nginx", "-V"], timeout=10)
        return (res.stderr + res.stdout) if res is not None else ""

    def quic(self) -> bool:
        """HTTP/3 for the sites: Mas's default HTTPS server holds the QUIC socket (ensure_default_tls)."""
        return "quic reuseport" in (self.host.read_text(templates.DEFAULT_TLS_PATH) or "")

    def behind(self) -> int | None:
        """The local port nginx listens on behind Caddy / Apache (None: nginx holds 80 and 443 itself)."""
        return self.front.port() if self.front is not None else None

    def site_content(self, site_id: str, domain: str, body: str, upstream: str = "", aliases: list[str] = ()) -> str:
        """The nginx site of an app (or Supabase): HTTPS on 443 by itself, or plain on a local port behind the front."""
        port = self.behind()
        if port:
            from mas.front import behind
            return behind(templates.vhost(site_id, domain, body, False, upstream, list(aliases)), port)
        cert = self.cert_folder(domain, list(aliases))
        return templates.vhost(site_id, domain, body, cert is not None, upstream, list(aliases), cert, self.quic())

    def front_site(self, site_id: str, names: list[str], rlog: ReleaseLog | None = None) -> None:
        """Its site on the front server (Caddy, Apache), pointing to nginx; nothing without a front."""
        if not self.behind() or not names:
            return
        from mas.front import FrontError
        folder = self.cert_folder(names[0], names[1:])
        cert = f"/etc/letsencrypt/live/{folder}" if folder else None
        try:
            path = self.front.site(site_id, names, cert)
        except FrontError as exc:
            raise DeployError(str(exc)) from None
        if rlog is not None and path:
            rlog.line(f"{self.front.get()['server']}: {path}")

    def _has_cert(self, domain: str) -> bool:
        return self.host.exists(f"/etc/letsencrypt/live/{domain}/fullchain.pem")

    def cert_folder(self, domain: str, aliases: list[str] = ()) -> str | None:
        """The certificate of these names: their own, else a wildcard one of Mas that covers them all
        (``mas cert wildcard``), else None."""
        if self._has_cert(domain):
            return domain
        from mas.acmedns import covering
        return covering(self.host, [domain, *aliases])

    def _cert_names(self, domain: str) -> list[str]:
        from mas.health import _read_cert  # cryptography, loaded only here
        return _read_cert(self.host, f"/etc/letsencrypt/live/{domain}/fullchain.pem")[1]

    def _install_vhost(self, app: dict, app_type: ServiceType, paths: AppPaths, rlog: ReleaseLog,
                       page: str | None = None) -> None:
        """Write the app vhost, or a placeholder serving the ``page`` status page."""
        available, enabled = vhost_paths(app["id"])
        for name in app_names(app):
            conflict = domain_conflict(self.host, name, {available, enabled})
            if not conflict and self.behind():
                conflict = self.front.conflict(name)
            if conflict:
                raise DeployError(f"{name} is already served by {conflict}")
        self.apply_maps(rlog)  # websocket map, log formats and the security header maps every vhost uses
        self._ensure_pages()
        body = self._vhost_body(app, app_type, paths, page)
        servers = self._upstream_servers(app)
        upstream = templates.upstream_block(app["id"], servers, self._weights(servers)) \
            if app_type in PROXY_TYPES and page is None and len(servers) > 1 else ""
        content = self.site_content(app["id"], app["domain"], body, upstream, app_aliases(app))
        self._nginx_apply(rlog, available, content, enabled)
        self.front_site(app["id"], app_names(app), rlog)

    # -- replacing a detected site ---------------------------------------------------
    # The app takes the names of a site nginx already serves. Nothing changes for visitors until the new
    # release is built: then the old files leave nginx and the app's vhost arrives in the same reload
    # (nginx reloads without dropping a connection). If the app does not answer, the old site comes back.

    def _hand_over(self, app: dict, app_type: ServiceType, paths: AppPaths, rlog: ReleaseLog) -> list[dict]:
        replaces = json.loads(app["replaces"])
        rlog.step(f"Taking over {', '.join(app_names(app))} from {replaces['service_id']}")
        moved: list[dict] = []
        backups = f"{PurePosixPath(self.config.db_path).parent}/backups/nginx"
        try:
            for f in replaces["files"]:
                target = self.host.readlink(f) if self.host.is_symlink(f) else None
                if target is not None:
                    self.host.remove(f)  # the file itself stays in sites-available
                    moved.append({"file": f, "link": target})
                elif self.host.is_file(f):
                    self.host.makedirs(backups, mode=0o700)
                    kept = f"{backups}/{PurePosixPath(f).name}.{time.strftime('%Y%m%d%H%M%S')}"
                    self.host.write_text(kept, self.host.read_text(f) or "", mode=0o600)
                    self.host.remove(f)
                    moved.append({"file": f, "backup": kept})
                else:
                    continue
                kept_in = f" (kept in {moved[-1]['backup']})" if "backup" in moved[-1] else ""
                rlog.line(f"{f} leaves nginx{kept_in}")
            self._install_vhost(app, app_type, paths, rlog)  # one nginx -t, one reload: no gap
        except Exception:
            self._give_back(app, moved, rlog, ours=False)
            raise
        return moved

    def _give_back(self, app: dict, moved: list[dict], rlog: ReleaseLog, ours: bool = True) -> None:
        """Put the replaced site back as it was (and remove the app's vhost)."""
        rlog.step("Restoring the previous site")
        for m in moved:
            if "link" in m:
                self.host.symlink_atomic(m["link"], m["file"])
            else:
                self.host.write_text(m["file"], self.host.read_text(m["backup"]) or "", mode=0o644)
        if ours:
            for path in vhost_paths(app["id"]):
                self.host.remove(path)
        test = self.host.run(["nginx", "-t"], timeout=60)
        if test is not None and test.ok:
            self.host.run(["systemctl", "reload", "nginx"], timeout=60)
            rlog.line("the previous site is served again")
        else:
            rlog.line("warning: nginx -t fails after restoring the previous site: "
                      + ((test.stderr if test else "nginx not found").strip()[-500:]))

    def _weights(self, servers: list[str]) -> list[int] | None:
        """The share of each backend: the one of its server, split between its instances. None (equal shares) when
        a server is not in the plan, such as an address typed by hand."""
        try:
            plan = json.loads(self.db.get_setting(WEIGHTS_SETTING) or "{}")
        except ValueError:
            return None
        hosts = ["self" if s.startswith("127.0.0.1:") else s.rsplit(":", 1)[0].strip("[]") for s in servers]
        if not isinstance(plan, dict) or any(type(plan.get(h)) is not int or plan[h] < 1 for h in hosts):
            return None
        each = [max(1, round(10 * plan[h] / hosts.count(h))) for h in hosts]
        divisor = math.gcd(*each)
        return [w // divisor for w in each]

    @staticmethod
    def _upstream_servers(app: dict) -> list[str]:
        cluster = json.loads(app.get("cluster_backends") or "[]")
        return [f"127.0.0.1:{p}" for _, p in app_instances(app)] + app_backends(app) + cluster

    def _prepare_domain(self, app: dict, app_type: ServiceType, paths: AppPaths, first: bool,
                        rlog: ReleaseLog) -> None:
        """Before building: the domain answers right away (status page on a first
        deploy) and gets its certificate, so visitors never hit another site's vhost."""
        rlog.step(f"Preparing {app['domain']}")
        self.check_domains(app, rlog)
        if app.get("replaces"):  # the replaced site keeps serving: only the certificate is prepared
            self._ensure_certificate(app, rlog)
            return
        page = "deploying" if first else None
        self._install_vhost(app, app_type, paths, rlog, page)
        if not self._has_cert(app["domain"]) and self._ensure_certificate(app, rlog):
            self._install_vhost(app, app_type, paths, rlog, page)  # now with HTTPS

    def check_domains(self, app: dict, rlog: ReleaseLog) -> list[dict]:
        """Like Vercel: does each name of the app point to this server? Logged, never blocking."""
        checks = check_app(app, server_ips(self.db, self.config), self.resolver)
        for check in checks:
            rlog.line(f"DNS {describe(check)}")
        if any(c["status"] != "ok" for c in checks):
            rlog.line("DNS: the site deploys anyway; a name gets HTTPS once it points here (DNS changes can take "
                      "a few minutes, up to 48 h at some registrars)")
        return checks

    def _wait_dns(self, domain: str, rlog: ReleaseLog) -> None:
        """Wait (bounded) until a freshly created DNS record is visible."""
        expected = server_ips(self.db, self.config)[0]
        if not expected or self.config.dns_wait_seconds <= 0:
            return
        deadline = time.monotonic() + self.config.dns_wait_seconds
        while True:
            ips = self.resolver(domain)
            if expected in ips:
                rlog.line(f"DNS: {domain} → {expected}")
                return
            if time.monotonic() >= deadline:
                rlog.line(f"DNS: {domain} resolves to {', '.join(ips) or 'nothing'} (expected {expected}), "
                          "trying anyway")
                return
            time.sleep(5)

    def _names_here(self, names: list[str]) -> list[str]:
        """The names whose DNS points to this server (all of them when its public IP is not known)."""
        expected = {ip for ip in server_ips(self.db, self.config) if ip}
        return [n for n in names if not expected or expected & set(self.resolver(n))]

    def _ensure_certificate(self, app: dict, rlog: ReleaseLog) -> bool:
        """Request a certificate if missing. True when a new one was obtained."""
        domain = app["domain"]
        # A name that does not resolve would make Let's Encrypt refuse every name: it waits for the next deploy.
        names = [n for n in app_names(app) if n == domain or self.resolver(n)]
        skipped = [n for n in app_names(app) if n not in names]
        if skipped:
            rlog.line(f"certificate: {', '.join(skipped)} left out until its DNS record exists")
        if self._has_cert(domain):
            covered = self._cert_names(domain)
            if not covered or set(names) <= set(covered):  # unreadable: keep it, as before
                return False
        elif self.cert_folder(domain, app_names(app)[1:]):  # a wildcard certificate covers every name
            return False
        held = self._cert_hold.get(domain)
        if held and time.monotonic() - held[0] < CERT_HOLD_SECONDS:
            rlog.line(f"certificate: not asked again for an hour, Let's Encrypt refused it: {held[1]}")
            return False
        self._wait_dns(domain, rlog)
        heard: list[str] = []

        class _Tee:  # the certbot output, to tell a refusal a retry cannot change
            def line(self, text: str) -> None:
                heard.append(text)
                rlog.line(text)

        def refused_for_good() -> bool:
            if not any("acme" in t.lower() or "urn:ietf" in t for t in heard):
                # certbot 2.1 on Python 3.11 (Debian 12) hides every answer of Let's Encrypt behind "AttributeError:
                # can't set attribute": the real one is in its own log
                said = self._certbot_said(domain)
                if said:
                    rlog.line(f"Let's Encrypt answered: {said}")
                    heard.append(said)
            final = next((m.group(0) for t in heard if (m := CERT_FINAL_RE.search(t))), None)
            if not final:
                return False
            # each failed try counts against Let's Encrypt's limit (5 an hour per name): a refusal by policy or a
            # limit already reached is not tried again in this deploy, nor in the next ones for an hour
            self._cert_hold[domain] = (time.monotonic(), final)
            rlog.line(f"warning: no certificate for {domain}: Let's Encrypt refuses it ({final}); the site is "
                      "served over HTTP, Mas asks again in an hour")
            return True

        if self.behind() and self.front.get()["server"] == "caddy":  # Caddy gets its own
            return False
        try:
            acme = certbot_options(self.host, self.config)
        except AcmeError as exc:
            rlog.line(f"warning: no certificate for {domain}: {exc} (config.toml, [deploy])")
            return False
        if self.behind():  # Apache through certbot's apache plugin
            rlog.step(f"Requesting a certificate for {', '.join(names)} (Apache)")
            got = self.front.certificate(names, self.config.letsencrypt_email, lambda argv: self._cmd(
                _Tee(), ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--unit",  # type: ignore[arg-type]
                         f"mas-certbot-{int(time.time())}", *argv]
                if self.host.run(["systemctl", "is-system-running"]) is not None else argv, timeout=300, check=False),
                acme)
            if not got and not refused_for_good():
                rlog.line(f"warning: no certificate for {domain} yet; the next deploy will retry")
            return got
        rlog.step(f"Requesting a certificate for {', '.join(names)}")
        contact = ["-m", self.config.letsencrypt_email] if self.config.letsencrypt_email else \
            ["--register-unsafely-without-email"]
        # mas.service has a read-only /etc (ProtectSystem=full): certbot's nginx plugin
        # checkpoints and restores files it cannot write from inside the sandbox, so it
        # runs as a transient unit of PID 1, like a certbot started from a shell.
        sandboxed = self.host.run(["systemctl", "is-system-running"]) is not None

        def command(wanted: list[str]) -> list[str]:
            certbot = ["certbot", "certonly", "--nginx", "--non-interactive", "--agree-tos", *contact, *acme,
                       "--cert-name", domain, "--expand", *(a for n in wanted for a in ("-d", n))]
            if not sandboxed:
                return certbot
            return ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--unit",
                    f"mas-certbot-{int(time.time())}", *certbot]

        certbot = command(names)
        rc = self._cmd(_Tee(), certbot, timeout=300, check=False)  # type: ignore[arg-type]
        if rc != 0:
            # One alias still served elsewhere (the parked www of a new domain) makes Let's Encrypt refuse every
            # name. Asked with it first: behind a CDN a name resolves elsewhere and is still validated.
            here = self._names_here(names)
            if domain in here and len(here) < len(names):
                away = ", ".join(n for n in names if n not in here)
                if self._has_cert(domain) and set(here) <= set(self._cert_names(domain)):
                    self._cert_hold[domain] = (time.monotonic(), f"{away} does not point to this server")
                    rlog.line(f"certificate: {away} left out until it points to this server")
                    return False
                rlog.line(f"certificate: {away} does not point to this server, asking again without it")
                heard.clear()
                certbot = command(here)
                rc = self._cmd(_Tee(), certbot, timeout=300, check=False)  # type: ignore[arg-type]
        if rc != 0 and refused_for_good():
            return False
        if rc != 0 and self.config.dns_wait_seconds > 0:
            # A just-created record is often not visible yet from every Let's Encrypt
            # vantage point ("Timeout during connect"): one retry usually succeeds.
            rlog.line("retrying in 20 s (new DNS records take a moment to be visible everywhere)")
            time.sleep(20)
            rc = self._cmd(rlog, certbot, timeout=300, check=False)
        if rc != 0:
            rlog.line(f"warning: no certificate for {domain} (DNS must point to this server); "
                      "the site is served over HTTP, the next deploy will retry")
            return False
        from mas import renewal
        for line in renewal.ensure(self.host):  # renewed by the system (or by Mas), served once renewed
            rlog.line(f"certificate: {line}")
        return True

    def _certbot_said(self, domain: str) -> str | None:
        """The error Let's Encrypt sent about this name, from certbot's own log (root's; certbot starts a new one at
        each run, and a line about another name is never taken)."""
        lines = self.host.tail("/var/log/letsencrypt/letsencrypt.log", 400, owner=0)
        if not lines:
            return None
        text = "\n".join(lines)
        found = re.findall(r"acme\.messages\.Error: (urn:ietf:params:acme:error:\S+ :: .{0,400})", text)
        found = [f for f in found if domain.lower() in f.lower()]
        return found[-1].strip() if found else None

    def _health(self, app: dict, app_type: ServiceType, workdir: str, rlog: ReleaseLog,
                port: int | None = None) -> None:
        rlog.step("Health check")
        timeout = self.config.healthcheck_timeout
        port = port or (app.get("port") if app_type in PROXY_TYPES else None)
        if port:
            ok, detail = self.health_check(f"http://{app.get('bind') or '127.0.0.1'}:{port}/", None, timeout)
        elif app.get("domain"):
            ok, detail = self.health_check(f"http://127.0.0.1:{self.behind()}/" if self.behind() else "http://127.0.0.1/",
                                           app["domain"], timeout)
        else:
            files = set(self.host.listdir(workdir))
            ok, detail = bool(files & {"index.html", "index.php"}), "index file"
        rlog.line(f"health: {'ok' if ok else 'FAILED'} ({detail})")
        if not ok:
            raise DeployError(f"health check failed: {detail}")

    def _mark_live(self, app: dict, release_id: int, path: str | None) -> None:
        for r in self.db.list_releases(app["id"], 200):
            if r["status"] == "live" and r["id"] != release_id:
                self.db.update_release(r["id"], status="superseded")
        self.db.update_release(release_id, status="live", path=path, finished_at=_now())
        self.db.update_app(app["id"], current_release=release_id)
        release = self.db.get_release(release_id) or {}
        if app.get("pending") and release.get("trigger") != "rollback":
            self.db.update_app(app["id"], pending=None)  # the head of the branch is built: nothing waits

    def _prune(self, app: dict, paths: AppPaths, rlog: ReleaseLog) -> None:
        """Keep the newest ``keep_releases`` release folders (and always ``current``)."""
        releases = [r for r in self.db.list_releases(app["id"], 500) if r["path"]]
        keep = {self.host.readlink(paths.current)}
        for r in releases:  # newest first; a failed build is no rollback target and must not push one out
            if len(keep - {None}) >= self.config.keep_releases:
                break
            if r["status"] != "failed":
                keep.add(r["path"])
        for r in releases:
            if r["path"] in keep:
                continue
            if self.host.exists(r["path"]):
                self.host.remove(r["path"])
                rlog.line(f"removed old release {PurePosixPath(r['path']).name}")
            self.db.update_release(r["id"], path=None)
        for name in self.host.listdir(paths.releases):
            if name.startswith(".tmp-"):
                self.host.remove(f"{paths.releases}/{name}")
        self._prune_logs(app["id"])
        self._prune_caches(app, paths, rlog)

    # Download caches of the package managers in the app's HOME (builds run with HOME=<app>/.home): every
    # dependency bump adds to them and nothing else removes them. Never the PHP sessions or temporary files there.
    BUILD_CACHES = (".npm/_cacache", ".cache/pip", ".cache/composer", ".cache/yarn", ".cache/pnpm",
                    ".local/share/pnpm/store", ".bun/install/cache")
    CACHE_MAX = 1024 ** 3

    @staticmethod
    def _tree_size(path: str, stop: int) -> int:
        total = 0
        try:
            for _top, _dirs, files, dir_fd in os.fwalk(path, follow_symlinks=False):
                for name in files:
                    try:
                        total += os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_size
                    except OSError:
                        continue
                if total > stop:
                    return total
        except OSError:
            pass
        return total

    def _prune_caches(self, app: dict, paths: AppPaths, rlog: ReleaseLog) -> None:
        """A build cache over CACHE_MAX is emptied, by the app's own user (the folder is the app's: a link put there
        leads nowhere root could be made to delete)."""
        user = app_user(app["id"])
        for rel in self.BUILD_CACHES:
            path = f"{paths.home}/{rel}"
            real = self._r(path)
            if os.path.islink(real) or not os.path.isdir(real):
                continue
            if self._tree_size(real, self.CACHE_MAX) <= self.CACHE_MAX:
                continue
            res = self.host.run(["runuser", "-u", user, "--", "rm", "-rf", "--", real], timeout=900)
            if res is not None and res.ok:
                rlog.line(f"emptied the build cache {rel} (over {self.CACHE_MAX // 1024 ** 3} GB)")

    KEEP_LOGS = 100

    def _prune_logs(self, app_id: str) -> None:
        """The build logs of the newest KEEP_LOGS deploys of an app stay (History); older ones go, as their releases
        did: a repository deployed at every push, or its previews, would otherwise pile them up for ever."""
        folder = self.data_dir / "logs" / app_id
        try:
            ids = sorted((int(n[:-4]) for n in os.listdir(folder) if re.fullmatch(r"\d{1,18}\.log", n)), reverse=True)
        except OSError:
            return
        for rid in ids[self.KEEP_LOGS:]:
            try:
                (folder / f"{rid}.log").unlink()
            except OSError:
                pass

    # -- managed apps ------------------------------------------------------------

    def client_for(self, app: dict):
        """The code host of an app: its GitLab when ``source`` is gitlab, else the GitHub App."""
        if (app.get("source") or "github") == "gitlab":
            return self.gitlab()
        return self.github()

    def _managed(self, app: dict, release: dict, rlog: ReleaseLog) -> None:
        gh = self.sources.pop(release["id"], None) or self.client_for(app)
        if gh is None:
            raise DeployError("GitLab not connected (Settings → GitLab)" if app.get("source") == "gitlab"
                              else "GitHub App not configured (Settings → GitHub)")
        app_type = ServiceType(app["type"])
        paths = app_paths(self.config, app["id"])
        user = app_user(app["id"])
        installation = app["installation_id"] or gh.installation_for(app["repo"])
        rlog.step(f"Deploying {app['repo']}@{app['branch']} ({app_type.value}) → {app['domain'] or 'no domain'}")

        commit = gh.commit(installation, app["repo"], release["sha"] or app["branch"])
        rlog.line(f"commit {commit['sha'][:7]} {commit['message']} ({commit['author']})")
        self.db.update_release(release["id"], sha=commit["sha"], message=commit["message"], author=commit["author"])
        env_vars = decrypt_env(load_fernet(self.host, self.config.secret_key_path), app["env"])
        shared: dict[str, str] = {}
        for extra in self.extra_env:
            shared.update(extra(app))
        if shared:
            rlog.line(f"project variables: {', '.join(sorted(k for k in shared if k not in env_vars))}")
            env_vars = {**shared, **env_vars}
        rlog.hide(env_vars)
        if app_type in PROXY_TYPES:
            self._exec_start(app, app_type, paths.current)  # fail early if python has no start command

        self._ensure_user(user, paths.home, rlog)
        for d in (self.config.apps_dir, paths.base, paths.releases):
            self._mkdir_public(d)
        self.host.makedirs(paths.home)
        self._system(rlog, ["chown", "-h", f"{user}:{user}", self._r(paths.home)])

        first = not self.host.exists(paths.current)
        try:
            self._managed_steps(app, app_type, release, paths, user, env_vars, gh, installation, commit, first, rlog)
        except Exception:
            if first and app["domain"] and not app.get("replaces"):  # a replaced site was given back
                try:  # visitors see "not available" instead of another site or a raw error
                    self._install_vhost(app, app_type, paths, rlog, page="unavailable")
                except Exception as exc:  # noqa: BLE001 - best effort, the original error matters
                    rlog.line(f"could not install the unavailable page: {exc}")
            raise

    def _managed_steps(self, app: dict, app_type: ServiceType, release: dict, paths: AppPaths, user: str,
                       env_vars: dict, gh: GitHubApp, installation: int, commit: dict, first: bool,
                       rlog: ReleaseLog) -> None:
        if app["domain"]:
            self._prepare_domain(app, app_type, paths, first, rlog)

        self._check_room(paths.releases)
        rlog.step("Cloning")
        tmp = f"{paths.releases}/.tmp-{release['id']}"
        self.host.remove(tmp)
        self._cmd(rlog, ["git", "clone", "--depth", "1", "--single-branch", "--branch", app["branch"],
                         clone_url(gh, app["repo"]), self._r(tmp)],
                  env=clone_env(gh, gh.token(installation)), timeout=600)
        head = self.host.run(["git", "-C", self._r(tmp), "rev-parse", "HEAD"])
        sha = head.stdout.strip() if head is not None and head.ok and head.stdout.strip() else commit["sha"]
        if sha != commit["sha"]:
            rlog.line(f"branch moved since the trigger, deploying {sha[:7]}")
            self.db.update_release(release["id"], sha=sha)
        previous = self.host.readlink(paths.current)
        rel = f"{paths.releases}/{sha}"
        if rel == previous or self.host.exists(rel):  # a kept release of this commit stays as it is: rollback target
            rel = f"{rel}-{release['id']}"
        self.host.remove(rel)
        self.host.rename(tmp, rel)
        self.db.update_release(release["id"], path=rel)
        self._system(rlog, ["chown", "-R", f"{user}:{user}", self._r(rel)])
        self._close_releases(app, app_type, paths, user, rlog)
        self._link_persistent(app, app_type, paths, rel, user, rlog)

        for hook in self.before_build:
            hook(app, rel, rlog)
        # The copies on the other servers build at the same time as this one.
        copies = self.spread(app, sha, rlog) if self.spread and json.loads(app.get("cluster") or "[]") \
            and app_type in PROXY_TYPES else None
        rlog.step("Building")
        try:
            self._build(app, app_type, rel, user, {**env_vars, "HOME": self._r(paths.home)}, rlog)
        except BaseException:
            if copies is not None:  # the token lent to the other servers does not wait for its hour to expire
                getattr(copies, "abandon", lambda: None)()
            raise
        export = self._static_export(app, app_type, rel)
        if export:
            rlog.line("Next.js static export (output: 'export'): serving out/ with nginx")
            self._close_releases(app, app_type, paths, user, rlog)  # nginx reads out/: its group, now that it exists
            app, app_type = export, ServiceType.STATIC
        if app.get("root_dir") and app_type not in PROXY_TYPES:
            # the folder comes from the repository: a symlink there (public -> /) would have nginx serve the server
            inside = os.path.realpath(self.host.real(rel))
            served = os.path.realpath(self.host.real(f"{rel}/{app['root_dir'].strip('/')}"))
            if served != inside and not served.startswith(inside + os.sep):
                raise DeployError(f"the folder to serve ({app['root_dir']}) leads outside the release (a symlink?)")

        if app_type in PROXY_TYPES and not self._can_supervise():
            # s6, a container or runit without chpst: nothing would keep the app's process running or restart it after a crash
            raise DeployError(f"this server runs {self.host.init_system} as init: an app with its own process needs "
                              "systemd, OpenRC, runit, dinit (with setpriv) or sysvinit with start-stop-daemon to keep it running "
                              "(static sites and PHP work here)")
        rlog.step(f"Switching current → {PurePosixPath(rel).name}")
        self.host.symlink_atomic(rel, paths.current)
        handed: list[dict] | None = None
        try:
            if app_type in PROXY_TYPES:
                if self.declared and not app.get("replica_of"):
                    try:
                        env_vars = {**env_vars, **self.declared(app, rel, rlog)}
                    except Exception as exc:  # noqa: BLE001 - mas.json is an extra: the app goes live without it
                        rlog.line(f"warning: mas.json not applied: {exc}")
                self._install_unit(app, app_type, paths, env_vars, rlog, workdir=rel)
            if app_type == ServiceType.PHP:
                self._php_pool(app, paths, user, rlog, env_vars)
            backends = copies() if copies else []
            if backends or app.get("cluster_backends"):
                app = {**app, "cluster_backends": json.dumps(backends) if backends else None}
                self.db.update_app(app["id"], cluster_backends=app["cluster_backends"])
            if app["domain"] and app.get("replaces"):
                handed = self._hand_over(app, app_type, paths, rlog)
            elif app["domain"]:
                rlog.step("nginx")
                self._install_vhost(app, app_type, paths, rlog)
            self._health(app, app_type, f"{rel}/out" if export else rel, rlog)
        except Exception as exc:  # a full disk (OSError) too: current never stays on a release that was not checked
            rlog.line(f"error: {exc}")
            if handed is not None:
                self._give_back(app, handed, rlog)
            if previous:
                rlog.step(f"Rolling back to {PurePosixPath(previous).name}")
                self.host.symlink_atomic(previous, paths.current)
                if app_type in PROXY_TYPES:
                    self._restart_instances(app)
                    # Said, not assumed: a previous release that does not start again (a database it needs, a
                    # variable changed since) leaves the site down, and the person must know it at once.
                    port = app.get("port")
                    if port:
                        back, detail = self.health_check(f"http://{app.get('bind') or '127.0.0.1'}:{port}/", None,
                                                         min(60, self.config.healthcheck_timeout))
                        rlog.line(f"the previous release {'answers again' if back else 'does NOT answer'} ({detail})")
                        if not back:
                            raise DeployError(f"{exc}; the previous release does not answer either ({detail}): "
                                              "the site is down") from exc
            raise

        self.db.set_setting(f"asleep:{app['id']}", None)  # just restarted: awake
        if handed is not None:
            replaced = json.loads(app["replaces"])["service_id"]
            self.db.update_app(app["id"], replaces=None)
            app = {**app, "replaces": None}
            self.db.audit("deploy", "replace", True, replaced, detail=f"now served by app {app['id']}")
            rlog.line(f"{replaced} is replaced by this app; its files stay where they were")
        if export:
            self._stop_unit(app, rlog)
        elif app_type not in PROXY_TYPES:
            self._drop_units(app, rlog)
        if app_type != ServiceType.PHP and phpfpm.has_pool(self.host, app["id"]):
            rlog.line("removing its PHP-FPM pool (not a PHP app anymore)")
            phpfpm.apply(self.host, app["id"], None)
        if app["domain"] and self._ensure_certificate(app, rlog):  # retry if it failed while preparing
            self._install_vhost(app, app_type, paths, rlog)
        previous = next((r for r in self.db.list_releases(app["id"], 20)
                         if r["status"] == "live" and r["id"] != release["id"] and r["path"]), None)
        self._mark_live(app, release["id"], rel)
        self._prune(app, paths, rlog)
        if app_type in PROXY_TYPES and not export and previous:
            self._watch(app, release["id"], previous["id"], rlog)
        for hook in self.after_live:
            hook(app["id"])

    # -- the minutes after a deploy ------------------------------------------------------

    WATCH_SECONDS = 600  # an app that passed its health check can still crash at its first real request or job
    WATCH_RESTARTS = 3   # systemd restarted it this many times since it went live
    WATCH_FAILS = 3      # or it did not answer at this many checks in a row (about one a minute)

    def _watched(self) -> dict:
        try:
            return json.loads(self.db.get_setting("deploy:watch") or "{}") or {}
        except ValueError:
            return {}

    def settling(self, app_id: str, now: float | None = None) -> bool:
        """Being deployed, or live for so little time that it is still watched: not the moment to put it to sleep."""
        w = self._watched().get(app_id)
        if w and (now or time.time()) <= w["until"]:
            return True
        return any(r["status"] in ("queued", "building") for r in self.db.list_releases(app_id, 5))

    def _restarts(self, app: dict) -> tuple[int, bool] | None:
        """(restarts of its units since they were started, one of them failed), or None without systemd."""
        if self.host.init_system != "systemd":
            return None
        total, failed = 0, False
        for unit, _ in app_instances(app):
            res = self.host.run(["systemctl", "show", unit, "--no-pager", "-pNRestarts", "-pActiveState"], timeout=15)
            if res is None or not res.ok:
                return None
            props = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
            total += int(props.get("NRestarts") or 0) if (props.get("NRestarts") or "0").isdigit() else 0
            failed = failed or props.get("ActiveState") == "failed"
        return total, failed

    def _listener(self, app: dict) -> list[int]:
        """The processes listening on the app's port: without systemd's restart counter (OpenRC's supervise-daemon
        restarts for ever and counts nothing), a crash loop shows as a new process at every look."""
        if not app.get("port"):
            return []
        from mas.collectors import ports as ports_collector  # ss, or /proc/net where there is none (BusyBox)
        return sorted({p for s in ports_collector.collect(ScanContext(self.host)) if s.port == app["port"] for p in s.pids})

    def _watch(self, app: dict, release_id: int, previous_id: int, rlog: ReleaseLog) -> None:
        if self.db.get_setting("deploy:watch:off") == "1":
            return
        seen = self._restarts(app)
        watched = self._watched()
        watched[app["id"]] = {"release": release_id, "previous": previous_id, "until": time.time() + self.WATCH_SECONDS,
                              "restarts": seen[0] if seen else None, "fails": 0,
                              "pids": None if seen else self._listener(app), "changes": 0}
        self.db.set_setting("deploy:watch", json.dumps(watched))
        rlog.line(f"watching it for {self.WATCH_SECONDS // 60} minutes: if it keeps crashing or stops answering, "
                  f"release #{previous_id} comes back on its own")

    def watch_tick(self, now: float | None = None) -> list[str]:
        """Roll back the apps deployed in the last minutes that crash in a loop or stopped answering. Returns them."""
        now = now or time.time()
        watched, rolled = self._watched(), []
        if not watched:
            return []
        for app_id, w in list(watched.items()):
            app = self.db.get_app(app_id)
            busy = any(r["status"] in ("queued", "building") for r in self.db.list_releases(app_id, 5)) if app else False
            if app is None or busy or app.get("current_release") != w["release"] or now > w["until"]:
                del watched[app_id]  # deployed again (or about to be), rolled back by hand, or it held
                continue
            if self.db.get_setting(f"asleep:{app_id}") == "1":
                w["fails"] = 0  # stopped on purpose: no answer and a "failed" unit (exit code 143) are no crash
                continue
            seen = self._restarts(app)
            ok, detail = self.health_check(f"http://{app.get('bind') or '127.0.0.1'}:{app['port']}/", None, 5) \
                if app.get("port") else (True, "")
            w["fails"] = 0 if ok else w["fails"] + 1
            if seen is None and "pids" in w:  # no systemd: count the times another process took the port
                pids = self._listener(app)
                if pids and w["pids"] and pids != w["pids"]:
                    w["changes"] = w.get("changes", 0) + 1
                w["pids"] = pids or w["pids"]
            why = None
            if seen and seen[1]:
                why = "its service failed"
            elif seen and w["restarts"] is not None and seen[0] - w["restarts"] >= self.WATCH_RESTARTS:
                why = f"it crashed and restarted {seen[0] - w['restarts']} times"
            elif w.get("changes", 0) >= self.WATCH_RESTARTS:
                why = f"it crashed and was started again {w['changes']} times"
            elif w["fails"] >= self.WATCH_FAILS:
                why = f"it stopped answering ({detail})"
            if why is None:
                continue
            del watched[app_id]
            note = f"{why} after going live: rolled back to #{w['previous']} on its own"
            self.db.update_release(w["release"], error=note[:500])
            try:
                rid = self.enqueue(app_id, "rollback", "watchdog", rollback_to=w["previous"])
                self._watch_rollbacks[rid] = w["release"]
                self.db.audit("watchdog", "auto-rollback", True, service_id=app_id, detail=note)
                rolled.append(app_id)
                if self.on_watch:
                    self.on_watch(app, note)
            except DeployError as exc:
                self.db.audit("watchdog", "auto-rollback", False, service_id=app_id, detail=f"{why}; {exc}"[:500])
        self.db.set_setting("deploy:watch", json.dumps(watched))
        return rolled

    def _rollback(self, app: dict, release: dict, rlog: ReleaseLog) -> None:
        undoes = self._watch_rollbacks.pop(release["id"], None)
        if undoes is not None and app.get("current_release") != undoes:  # a newer release went live in between
            raise DeployError("another release went live meanwhile: the automatic rollback is not needed anymore")
        target = release["path"]
        rlog.step(release["message"] or f"Rollback of {app['id']}")
        if app["mode"] == "adopted":
            self._adopted(app, release, rlog, reset_to=release["sha"])
            return
        if not target or not self.host.exists(target):
            raise DeployError("the release folder does not exist anymore")
        app_type = ServiceType(app["type"])
        paths = app_paths(self.config, app["id"])
        export = self._static_export(app, app_type, target)
        if export:
            self._close_releases(app, app_type, paths, app_user(app["id"]), rlog)  # nginx reads its out/
            app, app_type = export, ServiceType.STATIC
        previous = self.host.readlink(paths.current)
        self.host.symlink_atomic(target, paths.current)
        try:
            if app_type in PROXY_TYPES:
                self._restart_instances(app, rlog)
            if export and app["domain"]:
                self._install_vhost(app, app_type, paths, rlog)
            self._health(app, app_type, f"{target}/out" if export else target, rlog)
        except DeployError:
            if previous:
                self.host.symlink_atomic(previous, paths.current)
                if app_type in PROXY_TYPES:
                    self._restart_instances(app)
            raise
        self.db.set_setting(f"asleep:{app['id']}", None)  # just restarted: awake
        self._mark_live(app, release["id"], target)

    # -- adopted apps ----------------------------------------------------------------

    def _adopted(self, app: dict, release: dict, rlog: ReleaseLog, reset_to: str | None = None) -> None:
        path = app["path"]
        if not path or not self.host.exists(f"{path}/.git"):
            raise DeployError(f"{path} is not a git checkout")
        real = self.host.real(path)
        if os.path.realpath(real) != os.path.normpath(str(real)):
            # A link in the path (its user swapped the folder): the owner and the checkout would be another site's,
            # reset to this repository and built with that site's rights.
            raise DeployError(f"{path} goes through a symbolic link: point the app at the real folder instead")
        app_type = ServiceType(app["type"])
        uid = self.host.owner_uid(path)
        owner = next((u.name for u in load_users(self.host).values() if u.uid == uid), "root")
        if owner == "root":
            # The build runs the repository's own scripts (npm, pip, composer): never as root, or whoever can push to
            # the repository owns the server.
            raise DeployError(f"{path} belongs to root (or to no user of this server): Mas does not build a "
                              "repository's code as root. Give the folder to the site's user first, e.g. "
                              f"sudo chown -R {self.web_user() or 'www-data'}: {path}")
        rlog.step(f"Updating {path} in place (as {owner})")

        def git(*args: str, env: dict | None = None) -> None:
            self._cmd(rlog, ["git", "-C", self._r(path), *args], env=env, user=owner, timeout=600)

        status = self.host.run(["runuser", "-u", owner, "--", "git", "-C", self._r(path), "status", "--porcelain",
                                "--untracked-files=no"])
        if status is None or not status.ok:
            raise DeployError("cannot read the git status of the folder")
        if status.stdout.strip():
            raise DeployError("the folder has uncommitted changes; commit or discard them first:\n" + status.stdout)
        head = self.host.run(["runuser", "-u", owner, "--", "git", "-C", self._r(path), "rev-parse", "HEAD"])
        previous = head.stdout.strip() if head is not None and head.ok else None

        def untouched(target: str) -> None:
            """Refuse a reset that would overwrite a file git does not track (a local config.php, an upload): the
            new commit brings a file of the same name, and reset --hard replaces it without a word."""
            run = lambda *a: self.host.run(["runuser", "-u", owner, "--", "git", "-C", self._r(path), *a])  # noqa: E731
            local, tracked = run("ls-files", "-z", "--others"), run("ls-tree", "-r", "-z", "--name-only", target)
            if local is None or tracked is None or not local.ok or not tracked.ok:
                raise DeployError("cannot list the files of the folder and of the commit")
            clash = sorted(set(filter(None, local.stdout.split("\0"))) & set(filter(None, tracked.stdout.split("\0"))))
            if clash:
                raise DeployError("the commit adds files that already exist in the folder without being tracked by "
                                  "git; they would be overwritten. Move or commit them first: " + ", ".join(clash[:10])
                                  + (f" (and {len(clash) - 10} more)" if len(clash) > 10 else ""))

        if reset_to:
            untouched(reset_to)
            git("reset", "--hard", reset_to)
        else:
            gh = self.client_for(app)
            if gh is None:
                raise DeployError("GitHub App not configured (Settings → GitHub)")
            installation = app["installation_id"] or gh.installation_for(app["repo"])
            commit = gh.commit(installation, app["repo"], release["sha"] or app["branch"])
            self.db.update_release(release["id"], sha=commit["sha"], message=commit["message"],
                                   author=commit["author"])
            rlog.line(f"commit {commit['sha'][:7]} {commit['message']}")
            # The token never reaches the folder's user (its processes could read it from git's environment, or
            # send it elsewhere through the folder's git config): root fetches into a clean folder of its own, and
            # the user fetches from there, with no token.
            relay = f"{self.config.apps_dir.rstrip('/')}/.fetch-{app['id']}-{release['id']}"
            self.host.remove(relay)
            self._mkdir_public(self.config.apps_dir)
            try:
                self._cmd(rlog, ["git", "init", "--quiet", "--bare", self._r(relay)])
                self._cmd(rlog, ["git", "-C", self._r(relay), "fetch", "--quiet", "--depth", "50",
                                 clone_url(gh, app["repo"]), f"+refs/heads/{app['branch']}:refs/heads/mas-deploy"],
                          env=clone_env(gh, gh.token(installation)), timeout=600)
                self._system(rlog, ["chown", "-R", f"{owner}:", self._r(relay)])
                git("fetch", "--depth", "50", self._r(relay), "mas-deploy")
            finally:
                self.host.remove(relay)
            untouched("FETCH_HEAD")
            git("reset", "--hard", "FETCH_HEAD")
        head = self.host.run(["runuser", "-u", owner, "--", "git", "-C", self._r(path), "rev-parse", "HEAD"])
        sha = head.stdout.strip() if head is not None and head.ok else release["sha"]
        self.db.update_release(release["id"], sha=sha, path=path)

        try:
            rlog.step("Building")
            self._build(app, app_type, path, owner, {}, rlog)
            svc = self.find_service(app["service_id"]) if app.get("service_id") else None
            if svc is not None:
                actions = available_actions(svc)
                action = "restart" if "restart" in actions else ("reload" if "reload" in actions else None)
                if action:
                    rlog.step(f"{action} {svc.id} ({svc.manager.value})")
                    result = run_action(self.host, svc, action)
                    for line in result.output.splitlines():
                        rlog.line(line)
                    if not result.ok:
                        raise DeployError(f"{action} failed")
                    self.db.audit("deploy", action, True, svc.id, result.command, result.output)
            self._health(app, app_type, path, rlog, port=svc.port if svc else None)
        except DeployError:
            if previous and previous != sha:
                rlog.step(f"Rolling back to {previous[:7]}")
                self._cmd(rlog, ["git", "-C", self._r(path), "reset", "--hard", previous], user=owner, check=False)
                svc = self.find_service(app["service_id"]) if app.get("service_id") else None
                if svc is not None and "restart" in available_actions(svc):
                    run_action(self.host, svc, "restart")
            raise
        self._mark_live(app, release["id"], path)

    # -- removal -----------------------------------------------------------------------

    def remove_app(self, app_id: str, purge_files: bool = False) -> list[str]:
        """Stop and unregister an app. Configs are backed up; files kept unless purge."""
        app = self.db.get_app(app_id)
        if app is None:
            raise DeployError(f"unknown app {app_id}")
        done = []
        if app["mode"] == "managed":
            unit = unit_path(app_id, self.host.init_system)
            if self.host.exists(unit):
                self.host.run(["systemctl", "disable", "--now", unit_name(app_id)], timeout=120)
                self.host.backup(unit)
                self._remove_unit(unit)
                self.host.run(["systemctl", "daemon-reload"])
                done.append(f"removed {unit}")
            done += [f"removed {u}" for u in self._remove_extra_units(app_id, set(), None)]
            if phpfpm.has_pool(self.host, app_id):
                try:
                    phpfpm.apply(self.host, app_id, None)
                    done.append(f"removed its PHP-FPM pool mas-{app_id}")
                except phpfpm.FpmError as exc:  # the app is gone anyway: said, not fatal
                    done.append(f"could not remove its PHP-FPM pool: {exc}")
        if app["mode"] in self.remove_handlers:
            done += self.remove_handlers[app["mode"]](app, purge_files)
        if app["mode"] != "adopted":
            available, enabled = vhost_paths(app_id)
            if self.host.exists(available) or self.host.exists(enabled):
                self.host.backup(available)
                self.host.remove(enabled)
                self.host.remove(available)
                test = self.host.run(["nginx", "-t"])
                if test is not None and test.ok:
                    self.host.run(["systemctl", "reload", "nginx"])
            if self.behind():
                try:
                    self.front.remove(app_id)
                    done.append(f"removed its {self.front.get()['server']} site")
                except Exception as exc:  # noqa: BLE001 - the app is gone anyway: said, not fatal
                    done.append(f"warning: its front site stays: {exc}")
                done.append(f"removed {available}")
        if app["mode"] == "managed":
            self.host.remove(env_file(app_id))
            self.host.remove(shell_env_path(app_id))
            if purge_files:
                self.host.remove(app_paths(self.config, app_id).base)
                done.append("removed release files")
            else:
                aside = set_aside(self.host, str(app_paths(self.config, app_id).base))
                if aside:
                    done.append(f"its files (kept folders included) are kept in {aside}")
        self.db.delete_app(app_id)
        for hook in self.on_removed:
            try:
                note = hook(app_id)
            except Exception as exc:  # noqa: BLE001 - the app is gone already: report, do not fail
                note = f"warning: {exc}"
            if note:
                done.append(note)
        return done
