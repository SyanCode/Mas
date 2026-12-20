"""Server health checks: certificates, certbot renewal, nginx, DNS, memory. Read-only.

Each check explains the problem and, when there is a safe fix, the command
to run. Nothing here changes the system: a check that can be fixed from the
dashboard names its fix (``action``, ``target``), which mas.healthfix applies.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath

from cryptography import x509

from mas.collectors import ScanContext
from mas.collectors import nginx as nginx_collector
from mas.collectors import ports as ports_collector
from mas.collectors.nginx import NginxSite
from mas.collectors.ports import ListeningSocket
from mas.config import Config
from mas.host import Host

RENEWAL_DIR = "/etc/letsencrypt/renewal"
LIVE_DIR = "/etc/letsencrypt/live"
SOON_DAYS = 14
URGENT_DAYS = 7  # a certificate in use this close to its end: an error, sent by the server alerts


@dataclass
class Check:
    level: str  # error | warning | info
    category: str  # certificates | nginx | dns | memory
    title: str
    detail: str = ""
    fix: str | None = None
    action: str | None = None  # one-click fix in mas.healthfix
    target: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Lineage:
    name: str
    params: dict[str, str]
    domains: list[str]
    expires: datetime | None


def parse_renewal(text: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and not line.lstrip().startswith(("#", "[")):
            params.setdefault(key.strip(), value.strip().rstrip(","))
    return params


def _read_cert(host: Host, path: str) -> tuple[datetime | None, list[str]]:
    data = host.read_bytes(path)
    if not data:
        return None, []
    try:
        cert = x509.load_pem_x509_certificate(data)
    except ValueError:
        return None, []
    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
            x509.DNSName)
    except x509.ExtensionNotFound:
        names = [a.value for a in cert.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)]
    return cert.not_valid_after_utc, [str(n) for n in names]


def load_lineages(host: Host) -> list[Lineage]:
    out = []
    for conf in host.glob(f"{RENEWAL_DIR}/*.conf"):
        name = PurePosixPath(conf).name.removesuffix(".conf")
        params = parse_renewal(host.read_text(conf) or "")
        expires, domains = _read_cert(host, params.get("fullchain") or f"{LIVE_DIR}/{name}/fullchain.pem")
        out.append(Lineage(name, params, domains, expires))
    return out


def _covers(cert_name: str, name: str) -> bool:
    """A name of a certificate (``*.example.com`` covers one label under example.com) answers for ``name``."""
    if cert_name.startswith("*."):
        return name.count(".") == cert_name.count(".") and name.endswith(cert_name[1:])
    return cert_name == name


def check_certificates(host: Host, sites: list[NginxSite], lineages: list[Lineage],
                       now: datetime | None = None) -> list[Check]:
    now = now or datetime.now(timezone.utc)
    checks: list[Check] = []
    served = {n for s in sites for n in s.names}
    used_paths = {s.ssl_certificate for s in sites if s.ssl_certificate}

    for lin in lineages:
        live = f"{LIVE_DIR}/{lin.name}"
        cert_path = lin.params.get("cert") or f"{live}/cert.pem"
        retire = (f"sudo mkdir -p /root/letsencrypt-retired && sudo mv {RENEWAL_DIR}/{lin.name}.conf "
                  f"/root/letsencrypt-retired/")
        if not host.exists(cert_path):
            checks.append(Check("error", "certificates", f"{lin.name}: renewal config without certificate",
                                f"{RENEWAL_DIR}/{lin.name}.conf points to {cert_path}, which does not exist. "
                                "certbot fails on it at every run.", retire, "cert-retire", lin.name))
            continue
        used = (lin.params.get("fullchain") or f"{live}/fullchain.pem") in used_paths or any(
            _covers(d, n) for d in lin.domains for n in served)
        if lin.name.startswith("mas-wildcard-"):  # asked for on purpose (mas cert wildcard), also mounted by services
            used = True
        if not host.is_symlink(cert_path):
            checks.append(Check("error", "certificates", f"{lin.name}: broken certbot lineage",
                                f"{cert_path} should be a symlink to ../../archive; certbot skips this "
                                "certificate, it will never be renewed (usually a copy without `cp -a`).",
                                f"If unused: {retire}. If used: move it away and request a new one with "
                                f"`certbot certonly --nginx -d {lin.name}`.",
                                None if used else "cert-retire", None if used else lin.name))

        if lin.expires is not None:
            days = (lin.expires - now).days
            if days < 0:
                checks.append(Check("error" if used else "warning", "certificates", f"{lin.name}: expired",
                                    f"Expired on {lin.expires:%Y-%m-%d}." + ("" if used else " Not used by nginx.")))
            elif days < URGENT_DAYS and used:
                # an error, so the server alerts send it (once: the title does not change from day to day)
                checks.append(Check("error", "certificates", f"{lin.name}: expires within {URGENT_DAYS} days",
                                    f"Expires on {lin.expires:%Y-%m-%d} ({days} day{'s' if days != 1 else ''} left) "
                                    "and the renewal is failing: the site will show a security error to every "
                                    "visitor.",
                                    f"sudo certbot renew --cert-name {lin.name} --dry-run",
                                    "cert-renew-test", lin.name))
            elif days < SOON_DAYS:
                checks.append(Check("warning", "certificates", f"{lin.name}: expires in {days} days",
                                    "certbot renews 30 days before expiry: the renewal is failing.",
                                    f"sudo certbot renew --cert-name {lin.name} --dry-run",
                                    "cert-renew-test", lin.name))
        if not used:
            checks.append(Check(
                "info", "certificates", f"{lin.name}: not used by any enabled site",
                f"No nginx vhost loaded from nginx.conf serves {', '.join(lin.domains) or lin.name}; certbot still "
                "tries to renew it. Make sure no other program (Docker, another web server) uses it before removing.",
                f"sudo grep -R '{lin.name}' /etc/nginx /etc/docker /opt 2>/dev/null   # then, if really unused: "
                f"sudo certbot delete --cert-name {lin.name}",
                "cert-delete", lin.name,
            ))

        auth = lin.params.get("authenticator", "")
        hooks = " ".join(lin.params.get(k, "") for k in ("pre_hook", "post_hook"))
        if auth == "standalone" and "nginx" in hooks:
            checks.append(Check(
                "warning", "certificates", f"{lin.name}: renewal stops nginx",
                "The standalone authenticator stops nginx during the renewal: every site is down for a moment, "
                "and stays down if nginx fails to start again.",
                f"sudo sed -i -e 's/^authenticator = standalone$/authenticator = nginx/' -e '/^pre_hook = /d' "
                f"-e '/^post_hook = /d' {RENEWAL_DIR}/{lin.name}.conf",
                "renewal-nginx", lin.name,
            ))
        if auth == "webroot":
            for path in (lin.params.get("webroot_path") or "").split(","):
                if path.strip() and not host.is_dir(path.strip()):
                    checks.append(Check("warning", "certificates", f"{lin.name}: webroot missing",
                                        f"{path.strip()} does not exist; the HTTP challenge will fail."))

    if lineages:
        from mas import renewal
        unit = renewal.timer(host)
        res = host.run(["systemctl", "is-active", unit]) if unit else None
        if res is not None and res.stdout.strip() not in ("active", ""):
            checks.append(Check("warning", "certificates", f"{unit} is not active",
                                "Certificates are not renewed automatically.",
                                f"sudo systemctl enable --now {unit}", "certbot-timer", unit))
        if not host.exists(renewal.HOOK):
            checks.append(Check("warning", "certificates", "nginx is not reloaded after a renewal",
                                "certbot writes a renewed certificate but reloads nothing: nginx keeps serving the old "
                                "one until something else reloads it. Mas adds a hook that does it by itself while it "
                                "runs; one click adds it now.", None, "renewal-hook", "certbot"))
    return checks


def check_renewal(host: Host, db) -> list[Check]:
    """Where no distribution timer exists, Mas renews: its last run must have worked."""
    from mas import renewal
    if renewal.timer(host) or not renewal.has_certificates(host):
        return []
    failed = db.get_setting(renewal.FAILED)
    if failed:
        return [Check("error", "certificates", "The automatic renewal failed",
                      f"Mas runs certbot renew twice a day here (this system ships no renewal timer); the last run "
                      f"failed: {failed}", "sudo certbot renew")]
    return []


def check_nginx(host: Host, sites: list[NginxSite], sockets: list[ListeningSocket], front: dict | None = None) -> list[Check]:
    checks: list[Check] = []
    for site in sites:
        if site.ssl_certificate and "$" not in site.ssl_certificate and not host.exists(site.ssl_certificate):
            checks.append(Check("error", "nginx", f"{site.primary_name or site.files[0]}: certificate file missing",
                                f"{site.ssl_certificate} does not exist ({', '.join(site.files)}). "
                                "nginx will refuse to start or reload."))

    nginx_pids = {pid for s in sockets if s.process == "nginx" for pid in s.pids}
    if nginx_pids:
        res = host.run(["systemctl", "show", "nginx", "-p", "MainPID", "--value"])
        main = res.stdout.strip() if res is not None and res.ok else ""
        if main.isdigit() and int(main) not in nginx_pids:
            checks.append(Check(
                "error", "nginx", "nginx runs outside systemd",
                f"The nginx listening on 80/443 (pid {min(nginx_pids)}) is not the one systemd manages "
                f"(MainPID={main}). `systemctl reload nginx` has no effect and a restart will fail.",
                "sudo pkill -9 -x nginx; sleep 1; sudo systemctl start nginx   # sites down ~1 s",
                "nginx-systemd", "nginx",
            ))

    # Apache or Caddy holding the web ports: their sites keep working, but nginx (and so every app Mas deploys)
    # cannot answer on 80/443 next to them.
    others = {"apache2": "Apache", "httpd": "Apache", "caddy": "Caddy"}
    held = sorted({(s.port, others[s.process]) for s in sockets if s.port in (80, 443) and s.process in others})
    if front:  # nginx behind Caddy / Apache on purpose (mas front): it must listen on its local port
        if sockets and not any(s.port == front["port"] and s.process == "nginx" for s in sockets):
            checks.append(Check("error", "nginx", f"nginx does not listen on 127.0.0.1:{front['port']}",
                                f"{front['server'].capitalize()} sends the sites of Mas there: they answer 502 until "
                                "nginx listens again (systemctl reload nginx, or see nginx -t)."))
    elif held and not any(s.port in (80, 443) and s.process == "nginx" for s in sockets):
        names = sorted({n for _, n in held})
        checks.append(Check(
            "warning", "nginx", f"{' and '.join(names)} hold{'s' if len(names) == 1 else ''} the web ports",
            f"{', '.join(f'{n} listens on {p}' for p, n in held)}. Mas shows and reloads their sites, but the apps it "
            "deploys are served by nginx, which cannot listen there at the same time. Move those sites to apps of "
            "Mas, or put nginx on other ports behind them.",
        ))

    test = host.run(["nginx", "-t"])
    if test is not None and not test.ok:
        checks.append(Check("error", "nginx", "nginx configuration test fails",
                            (test.stderr or test.stdout).strip()[-1500:]))
    return checks


def check_front(host: Host, manager, front: dict, sockets: list[ListeningSocket]) -> list[Check]:
    """Caddy or Apache in front of nginx (mas front): every site of the server goes through it, so a broken
    configuration, a stopped service or a server that left the web ports takes them all down."""
    name = front["server"].capitalize()
    out: list[Check] = []
    unit = "caddy" if front["server"] == "caddy" else ("apache2" if host.is_dir("/etc/apache2") else "httpd")
    state = host.run(["systemctl", "is-active", unit])
    if state is not None and not state.ok:
        out.append(Check("error", "nginx", f"{name} is not running",
                         f"Every site of this server goes through {name} ({unit}), which is "
                         f"{(state.stdout or 'stopped').strip()}: they cannot be reached.",
                         fix=f"sudo systemctl start {unit}   # then: sudo journalctl -u {unit} -n 50"))
    processes = {"caddy": {"caddy"}, "apache": {"apache2", "httpd"}}[front["server"]]
    if sockets and not any(s.port in (80, 443) and s.process in processes for s in sockets):
        out.append(Check("error", "nginx", f"{name} does not listen on the web ports",
                         f"Nothing of {name} listens on 80 or 443: visitors cannot reach the sites."))
    ok, output = manager._test(front["server"])
    if not ok and output not in ("caddy not found", "apachectl not found"):  # no binary to ask: say nothing
        out.append(Check("error", "nginx", f"{name} configuration test fails",
                         f"{output}\n\nIt keeps the configuration it loaded, but its next reload or restart fails "
                         "and every site goes down."))
    return out


SWAP_FILE = "/swapfile"
SWAP_BELOW_MB = 8192  # servers with less RAM than this get a swap file as a safety net


def meminfo(host: Host) -> dict[str, int]:
    """/proc/meminfo in MB."""
    out: dict[str, int] = {}
    for line in (host.read_text("/proc/meminfo") or "").splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key] = int(parts[0]) // 1024
    return out


def swap_size_mb(total_mb: int) -> int:
    """The swap file Mas creates: 1 GB on very small servers, 2 GB otherwise."""
    return 1024 if total_mb < 1536 else 2048


def check_memory(host: Host) -> list[Check]:
    mem = meminfo(host)
    total, swap = mem.get("MemTotal"), mem.get("SwapTotal")
    if not total or swap is None or swap > 0 or total >= SWAP_BELOW_MB or host.exists(SWAP_FILE):
        return []
    size = swap_size_mb(total)
    return [Check(
        "warning", "memory", f"No swap on a server with {total / 1024:.1f} GB of RAM",
        "When the memory is full, the kernel kills a process (often the database or a site) instead of "
        f"slowing down. A {size // 1024} GB swap file, used only in that case (vm.swappiness=10), avoids it.",
        f"sudo fallocate -l {size}M {SWAP_FILE} && sudo chmod 600 {SWAP_FILE} && sudo mkswap {SWAP_FILE} && "
        f"sudo swapon {SWAP_FILE}   # then add it to /etc/fstab",
        "swap-create", "swapfile",
    )]


OOM_KILLED = re.compile(r"Killed process (\d+) \(([^)]{1,64})\)")
OOM_MEMCG = re.compile(r"oom-kill:.*?\bconstraint=(\w+).*?\btask_memcg=([^,\s]+).*?\btask=([^,\s]{1,64})")


DMESG_TIME = re.compile(r"^\[\s*(\d+)\.\d+\]\s?")


def _parse_oom(lines: list[str]) -> list[dict]:
    kills: list[dict] = []
    pending: dict | None = None
    for line in lines[-20000:]:
        if m := OOM_MEMCG.search(line):  # the line before "Killed process": which cgroup, which limit
            unit = m.group(2).rstrip("/").rsplit("/", 1)[-1]
            pending = {"name": m.group(3), "unit": unit if unit.endswith((".service", ".scope")) else "",
                       "own_limit": m.group(1) == "CONSTRAINT_MEMCG"}
        elif m := OOM_KILLED.search(line):
            kill = pending if pending and pending["name"] == m.group(2) else {"name": m.group(2), "unit": "",
                                                                              "own_limit": "Memory cgroup" in line}
            kills.append(kill)
            pending = None
    return kills


def oom_kills(host: Host) -> tuple[list[dict], str | None]:
    """Processes the kernel killed for lack of memory: ([{name, unit, own_limit}], over which time: "day" (the last
    24 hours), "boot" (since the server started) or None when nothing could be read).

    The kernel journal where there is one (systemd); else the kernel's own buffer (dmesg: Alpine, OpenRC), its lines
    stamped in seconds since boot; else the kernel's counter alone, without names."""
    res = host.run(["journalctl", "-k", "--since=-24h", "--no-pager", "-q", "-o", "cat"], timeout=20)
    journal = _parse_oom(res.stdout.splitlines()) if res is not None and res.ok else None
    if journal:
        return journal, "day"
    # journalctl without a running journald (a container, a minimal image) reads nothing: the kernel's buffer too
    res = host.run(["dmesg"], timeout=20)
    if res is not None and res.ok and res.stdout.strip():
        lines = res.stdout.splitlines()
        try:
            uptime = float((host.read_text("/proc/uptime") or "").split()[0])
        except (IndexError, ValueError):
            uptime = None
        if uptime is not None and any(DMESG_TIME.match(x) for x in lines[:5]):
            since = uptime - 86400
            return _parse_oom([x for x in lines if (m := DMESG_TIME.match(x)) and int(m.group(1)) >= since]), "day"
        return _parse_oom(lines), "boot"
    if journal is not None:
        return [], "day"
    vmstat = host.read_text("/proc/vmstat") or ""
    count = next((int(v) for k, _, v in (x.partition(" ") for x in vmstat.splitlines())
                  if k == "oom_kill" and v.strip().isdigit()), None)
    if count is None:
        return [], None
    return [{"name": "", "unit": "", "own_limit": False}] * count, "boot"


def check_oom(host: Host) -> list[Check]:
    kills, span = oom_kills(host)
    if not span or not kills:
        return []
    names = Counter(f"{k['name']} ({k['unit']})" if k["unit"] else k["name"] for k in kills)
    listed = ", ".join(f"{n} ×{c}" if c > 1 else n for n, c in names.most_common(6) if n)
    listed = listed or "The kernel counted them, without saying which ones here (no journal and no dmesg)"
    own = [k for k in kills if k["own_limit"]]
    if own and len(own) == len(kills):
        why = ("They reached the memory limit of their own service (an app's limit is set on the Resources "
               "page): raise it, or find what makes the app grow.")
        fix = "Raise the app's memory limit on the Resources page"
    else:
        why = ("The whole server ran out of memory: the kernel killed a process to make room (often the "
               "database or a site). Add swap, give heavy apps a memory limit, or move to a bigger server.")
        fix = "See Resources → Memory by service for what uses the most, then add swap or a memory limit"
    when = "in the last 24 hours" if span == "day" else "since the server started"
    level = "info" if span == "boot" else "error" if len(kills) >= 3 else "warning"
    return [Check(level, "memory",
                  f"{len(kills)} process{'es' if len(kills) > 1 else ''} killed for lack of memory {when}",
                  f"{listed}. {why}", fix, target="oom")]


def _resolve(name: str) -> list[str]:
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(name, None, socket.AF_INET)})
    except OSError:
        return []


def resolve_all(names: set[str], resolver=_resolve) -> dict[str, list[str]]:
    names = {n for n in names if "." in n and not n.startswith(("*", "~"))}
    results: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = {pool.submit(resolver, n): n for n in sorted(names)}
        done, _ = wait(futures, timeout=15)
        for fut in done:
            results[futures[fut]] = fut.result()
    return results


def majority_ip(results: dict[str, list[str]]) -> str | None:
    """The address most served domains resolve to (at least two): this server."""
    counts = Counter(ip for ips in results.values() for ip in ips)
    if counts and counts.most_common(1)[0][1] >= 2:
        return counts.most_common(1)[0][0]
    return None


def guess_public_ip(host: Host, resolver=_resolve) -> str | None:
    sites = nginx_collector.collect(ScanContext(host))
    return majority_ip(resolve_all({n for s in sites for n in s.names}, resolver))


def check_dns(names: set[str], public_ip: str | None, resolver=_resolve) -> list[Check]:
    results = resolve_all(names, resolver)
    server_ip = public_ip or majority_ip(results)
    checks = []
    for name, ips in sorted(results.items()):
        if not ips:
            checks.append(Check("warning", "dns", f"{name} does not resolve",
                                "No DNS record: the site is unreachable and its certificate cannot be renewed."))
        elif server_ip and server_ip not in ips:
            checks.append(Check("warning", "dns", f"{name} points elsewhere",
                                f"{name} resolves to {', '.join(ips)}, not to this server ({server_ip}). "
                                "Its vhost/certificate here are probably leftovers.",
                                "Update the DNS record, or remove the vhost and `certbot delete` its certificate."))
    return checks


STALE_BACKUP_DAYS = 3


def check_backups(db, now: float | None = None, directory: str | None = None) -> list[Check]:
    """Mas's own backup: there should be a recent one (the nightly backup, or one made by hand)."""
    from mas import selfbackup

    now = now or time.time()
    found = selfbackup.list_backups(directory or selfbackup.BACKUP_DIR)
    auto = selfbackup.auto_enabled(db)
    out = []
    try:
        remote = json.loads(db.get_setting("selfbackup:remote") or "null") or {}
    except ValueError:
        remote = {}
    if failed := db.get_setting(selfbackup.FAILED):
        out.append(Check("error", "backup", "The nightly backup of Mas failed", failed,
                         "sudo mas backup create   # shows the cause; free disk space if it is full"))
    if remote.get("enabled") and (failed := db.get_setting("selfbackup:remote:failed")):
        out.append(Check("error", "backup", "A backup did not reach the remote storage", failed,
                         "Settings → Backup of Mas → Test the storage (keys, bucket, network)"))
    try:
        verified = json.loads(db.get_setting("selfbackup:remote:verified") or "null") or {}
    except ValueError:
        verified = {}
    if remote.get("enabled") and verified and not verified.get("ok"):
        out.append(Check("error", "backup", "The last remote copy could not be read back",
                         f"{verified.get('name', '')}: {verified.get('error', '')}",
                         "Settings → Backup of Mas → Check the last copy (storage keys, recovery key)"))
    try:
        sample = json.loads(db.get_setting("selfbackup:remote:sample") or "null") or {}
    except ValueError:
        sample = {}
    if remote.get("enabled") and sample and not sample.get("ok"):
        out.append(Check("error", "backup", "A remote copy of a service could not be read back",
                         f"{sample.get('app_id', '')} — {sample.get('name', '')}: {sample.get('error', '')}",
                         "Settings → Backup of Mas → Check the last copy   # then make a new backup of that service"))
    try:
        protection = json.loads(db.get_setting("selfbackup:remote:protection") or "null") or {}
    except ValueError:
        protection = {}
    if remote.get("enabled") and protection.get("protected") is False:
        out.append(Check(
            "warning", "backup", "A stolen storage key could erase the remote copies",
            ("The access key can delete files" if protection.get("can_delete") else "The access key can overwrite files")
            + " and the bucket keeps no previous versions. Mas never deletes a copy: turn on versioning (with a rule "
            "removing old versions after some days) or Object Lock on the bucket, and give Mas a key without the "
            "right to delete.",
            "Settings → Backup of Mas → Test the storage   # after changing the bucket"))
    for setting, what, where in (("stack_backup:failed", "The nightly backup", "Backups"),
                                 ("kept_backup:failed", "The nightly backup of the kept folders", "Kept folders")):
        try:
            failed = json.loads(db.get_setting(setting) or "{}") or {}
        except ValueError:
            failed = {}
        for app_id, info in sorted(failed.items()):
            if isinstance(info, dict) and db.get_app(app_id) is not None:
                out.append(Check("error", "backup", f"{what} of {app_id} failed", str(info.get("error", ""))[:300],
                                 f"Apps → {app_id} → {where} → Back up now   # shows the cause; a full disk is the usual one"))
    for setting, what, where in (("stack_backup:checks", "A backup", "Backups"),
                                 ("kept_backup:checks", "A backup of the kept folders", "Kept folders")):
        try:
            checks = json.loads(db.get_setting(setting) or "{}") or {}
        except ValueError:
            checks = {}
        for app_id, per_name in sorted(checks.items()):
            if not isinstance(per_name, dict) or not per_name or db.get_app(app_id) is None:
                continue
            check = max(per_name.values(), key=lambda c: c.get("name", ""))  # the newest backup that was checked
            if not check.get("ok"):
                out.append(Check("error", "backup", f"{what} of {app_id} cannot be restored",
                                 f"{check.get('name', '')}: {check.get('error', '')}",
                                 f"Apps → {app_id} → {where} → Back up now, then Check it   # a disk that damages files: see dmesg"))
    try:
        copies = json.loads(db.get_setting("selfbackup:remote:copies") or "{}") or {}
    except ValueError:
        copies = {}
    from mas.offsite import SAMPLE_MAX
    too_big = sorted(app_id for app_id, c in copies.items()
                     if remote.get("enabled") and c.get("size", 0) > SAMPLE_MAX and db.get_app(app_id) is not None)
    if too_big:
        out.append(Check("info", "backup", "Some remote service copies are too large to be read back",
                         f"{', '.join(too_big)}: over {SAMPLE_MAX / 1024 ** 3:g} GB, the weekly check skips them. "
                         "Restore one on a test server now and then to be sure it works.",
                         "Apps → the service → Backups → Restore (on a test server)"))
    if remote.get("enabled") and not remote.get("key_seen"):
        out.append(Check("warning", "backup", "Write down the recovery key of the remote copies",
                         "The copies sent to the storage are encrypted with it: if this server is lost, they cannot "
                         "be restored without it.",
                         "Settings → Backup of Mas → Show the recovery key   # or: sudo mas backup key"))
    if not found:
        return out + [Check("warning", "backup", "Mas has no backup yet",
                      "Its database and secret key are the only copy of your apps, domains and secrets: a lost disk "
                      "means starting again." + ("" if auto else " The nightly backup is off."),
                      "sudo mas backup create   # or Settings → Backup of Mas")]
    age = (now - found[0]["modified"]) / 86400
    if age > STALE_BACKUP_DAYS:
        return out + [Check("warning", "backup", f"The last backup of Mas is {int(age)} days old",
                      "The nightly backup is off or failing (see the history)." if not auto else
                      "The nightly backup should have run: look at the history for a failure.",
                      "sudo mas backup create")]
    return out


TOKEN_IDLE_DAYS = 60


def idle_tokens(db, now: float | None = None) -> list[dict]:
    """API tokens still valid but unused (or never used) for TOKEN_IDLE_DAYS days: forgotten keys to the server."""
    now = time.time() if now is None else now
    out = []
    for t in db.list_api_tokens():
        if t["expires_at"] is not None and t["expires_at"] < now:
            continue  # refused already
        try:
            seen = datetime.fromisoformat(t["last_used"] or t["created_at"]).timestamp()
        except (TypeError, ValueError):
            continue
        days = int((now - seen) // 86400)
        if days >= TOKEN_IDLE_DAYS:
            out.append({**t, "idle_days": days})
    return out


def check_tokens(db, now: float | None = None) -> list[Check]:
    idle = idle_tokens(db, now)
    if not idle:
        return []

    def label(t: dict) -> str:
        when = f"{t['idle_days']} days" if t["last_used"] else "never used"
        return f"{t['name']} (#{t['id']}, {when})"
    names = ", ".join(label(t) for t in idle[:8])
    return [Check(
        "warning", "security", f"API tokens unused for {TOKEN_IDLE_DAYS} days",
        f"{names}{' …' if len(idle) > 8 else ''}. A forgotten token still opens the server to whoever copied it "
        "(an old CI, a laptop): revoke what nothing uses anymore.",
        fix="Settings → Claude → Revoke, or: sudo mas token revoke <id>", action="tokens-revoke-idle", target="idle")]


RESTORE_COPY_DAYS = 30
RESTORE_COPY_RE = re.compile(r"\.before-restore-\d{8}-\d{6}(?:-\d+)?$")


def old_restore_copies(host: Host, config: Config, now: float | None = None) -> list[str]:
    """Copies an earlier restore kept under their date (never the latest ``.before-restore``), older than a month."""
    now = now or time.time()
    stacks = str(PurePosixPath(config.apps_dir).parent / "stacks")
    patterns = [f"{stacks}/*/data.before-restore-*", f"{config.apps_dir.rstrip('/')}/*/shared.before-restore-*",
                "/etc/mas/*.before-restore-*",
                f"{os.path.dirname(config.db_path)}/*.before-restore-*"]
    out = []
    for path in sorted({p for pattern in patterns for p in host.glob(pattern)}):
        try:
            age = now - host.real(path).lstat().st_mtime
        except OSError:
            continue
        if RESTORE_COPY_RE.search(path) and age > RESTORE_COPY_DAYS * 86400:
            out.append(path)
    return out


def check_restore_copies(host: Host, config: Config) -> list[Check]:
    old = old_restore_copies(host, config)
    if not old:
        return []
    return [Check(
        "info", "backup", f"Copies kept by earlier restores, over {RESTORE_COPY_DAYS} days old",
        f"{', '.join(old[:6])}{' …' if len(old) > 6 else ''}. A restore never deletes the data it replaces; once "
        "the restored service works, these older copies only take disk space. The latest copy of each service is "
        "never listed.", fix="Remove them by hand, or with the button", action="restore-copies-clean", target="old")]


REMOVED_DAYS = 30
REMOVED_RE = re.compile(r"\.removed-(\d{8}-\d{6})(?:-\d+)?$")


def old_removed_folders(host: Host, config: Config, now: float | None = None) -> list[str]:
    """Folders of apps and services removed over a month ago (Mas sets them aside instead of deleting them), dated
    by their name: a rename keeps the folder's own time."""
    now = now or time.time()
    stacks = str(PurePosixPath(config.apps_dir).parent / "stacks")
    patterns = [f"{config.apps_dir.rstrip('/')}/*.removed-*", f"{stacks}/*.removed-*",
                f"{os.path.dirname(config.db_path)}/backups/stacks/*.removed-*"]
    out = []
    for path in sorted({p for pattern in patterns for p in host.glob(pattern)}):
        m = REMOVED_RE.search(path)
        if not m or host.is_symlink(path) or not host.is_dir(path):
            continue
        try:
            when = datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").timestamp()
        except ValueError:
            continue
        if now - when > REMOVED_DAYS * 86400:
            out.append(path)
    return out


def check_removed_folders(host: Host, config: Config) -> list[Check]:
    old = old_removed_folders(host, config)
    if not old:
        return []
    return [Check(
        "info", "backup", f"Folders of apps and services removed over {REMOVED_DAYS} days ago",
        f"{', '.join(old[:6])}{' …' if len(old) > 6 else ''}. Removing an app or a service keeps its files under "
        "a dated name, in case they were still needed; a month later they only take disk space.",
        fix="Remove them by hand, or with the button", action="removed-folders-clean", target="old")]


def check_accounts(db) -> list[Check]:
    """Administrators without two-factor: a guessed or reused password is enough to take the whole server."""
    bare = [u["username"] for u in db.list_users() if u["role"] == "admin" and not u["totp_secret"]]
    if not bare:
        return []
    return [Check(
        "warning", "security", "Administrator accounts without two-factor authentication",
        f"{', '.join(bare[:8])}{' …' if len(bare) > 8 else ''}: a password found elsewhere (a leak, a reused "
        "password) is enough to run anything on this server. A code from an authenticator app stops that.",
        fix="Each of them: Settings → Account → Two-factor authentication → Turn on")]


def openrc_old_env(host: Host) -> list[str]:
    """Apps whose OpenRC variables file predates the _masenv_ prefix (written by root's shell as is)."""
    return sorted(p.rsplit("/", 1)[-1][:-len(".env.sh")] for p in host.glob("/etc/mas/apps/*.env.sh")
                  if (host.read_text(p) or "").strip() and not (host.read_text(p) or "").startswith("_masenv_"))


def units_without_sandbox_update(host: Host) -> list[str]:
    """Apps whose systemd unit was written before ProtectProc=invisible (the other processes out of sight)."""
    found = set()
    for path in host.glob("/etc/systemd/system/mas-app-*.service"):
        m = re.fullmatch(r"mas-app-([^.]+)(?:\.\d+)?\.service", path.rsplit("/", 1)[-1])
        if m and "ProtectProc=" not in (host.read_text(path) or ""):
            found.add(m.group(1))
    return sorted(found)


def check_link_protection(host: Host) -> list[Check]:
    """fs.protected_hardlinks and fs.protected_symlinks: off (the kernel's default, which systemd turns on but Alpine
    or Devuan may not), any user may hard-link /etc/shadow into a folder of theirs, or plant a link in /tmp, and wait
    for a program run as root to read or write through it."""
    off = [name for name in ("protected_hardlinks", "protected_symlinks")
           if (host.read_text(f"/proc/sys/fs/{name}", 16) or "").strip() == "0"]
    if not off:
        return []
    return [Check("warning", "security", "Links to other users' files are allowed",
                  f"{' and '.join('fs.' + n for n in off)} {'is' if len(off) == 1 else 'are'} off: a user of this "
                  "server (an app's, a service's) can link a file they cannot read, such as /etc/shadow, into a "
                  "folder of theirs, and a program run as root that reads or writes it there (a log viewer, a "
                  "backup) works on the real file.",
                  "printf 'fs.protected_hardlinks = 1\\nfs.protected_symlinks = 1\\n' | sudo tee "
                  "/etc/sysctl.d/60-mas-protect-links.conf && sudo sysctl -p /etc/sysctl.d/60-mas-protect-links.conf",
                  action="protect-links", target="links")]


def check_platform(host: Host) -> list[Check]:
    """What this kind of machine cannot do (mas.platform), so nobody discovers it at the first deployment."""
    from mas.platform import detect_init
    out = []
    init = detect_init(host)
    if init == "sysvinit":
        out.append(Check("info", "platform", "sysvinit: apps run without systemd's sandbox",
                         "Node, Next.js and Python apps run from /etc/init.d/mas-app-* scripts that start them again "
                         "after a crash, as their own user, but with no memory limit (no cgroup is set up here) and "
                         "without the read-only system, private /tmp and other protections systemd adds.",
                         "Use a systemd distribution for apps you do not trust, or run them as a ready-made "
                         "service (container)."))
    if init in ("runit", "dinit"):
        out.append(Check("info", "platform", f"{init}: apps run without systemd's sandbox",
                         f"Node, Next.js and Python apps run as {init} services "
                         f"({'/etc/sv' if init == 'runit' else '/etc/dinit.d'}/mas-app-*) that {init} starts "
                         "again after a crash, as their own user, but with no memory limit (no cgroup is set up here) "
                         "and without the read-only system, private /tmp and other protections systemd adds.",
                         "Use a systemd distribution for apps you do not trust, or run them as a ready-made "
                         "service (container)."))
    if init == "openrc":
        out.append(Check("info", "platform", "OpenRC: apps run without systemd's sandbox",
                         "Node, Next.js and Python apps run under supervise-daemon (/etc/init.d/mas-app-*), as "
                         "their own user, with memory limits through cgroups, but without the read-only system, "
                         "private /tmp and other protections systemd adds.",
                         "Use a systemd distribution for apps you do not trust, or run them as a ready-made "
                         "service (container)."))
        # Before the _masenv_ prefix, an app variable such as command_user reached openrc-run's root shell:
        # those files stay as they were until the app is deployed again.
        if old := openrc_old_env(host):
            out.append(Check("error", "security", "Deploy these apps again (security update)",
                             f"{', '.join(old)}: their variables are still in the old format, which let a variable "
                             "named like an OpenRC setting (command_user...) change who runs the app.",
                             "sudo mas deploy --all   # or Apps → each one → Deploy",
                             action="apps-redeploy", target="openrc-env"))
    elif old_units := units_without_sandbox_update(host):
        out.append(Check("info", "security", "Apps without the latest protections",
                         f"{', '.join(old_units)}: written by an older version, their service can still see the "
                         "processes of the other apps and of Mas. Deploying them again adds it (and the other "
                         "protections of this version).",
                         "sudo mas deploy --all   # or Apps → each one → Deploy",
                         action="apps-redeploy", target="systemd-units"))
    if host.is_dir("/etc/localtime"):
        out.append(Check("warning", "platform", "/etc/localtime is a folder",
                         "Docker made it one when a container mounted the time zone of a server that had none (Alpine "
                         "without tzdata): containers that mount it fail to start, and installing a time zone fails.",
                         "sudo rmdir /etc/localtime && sudo apk add tzdata && sudo setup-timezone -z UTC",
                         action="localtime-fix", target="localtime"))
    if host.exists("/sys/fs/cgroup") and not host.exists("/sys/fs/cgroup/cgroup.controllers") \
            and host.is_dir("/sys/fs/cgroup/memory"):
        out.append(Check("info", "platform", "cgroup v1: only Mas apps are measured",
                         "The Resources page and sleep when idle read cgroup v2.",
                         "Boot with systemd.unified_cgroup_hierarchy=1"))
    return out


UFW_WEB_PROFILES = {"80": ("nginx http", "nginx full", "apache", "apache full", "www", "www full"),
                    "443": ("nginx https", "nginx full", "apache secure", "apache full", "www secure", "www full")}


def _ufw_allows(status: str, port: str, proto: str = "tcp") -> bool:
    """`ufw status` lists e.g. "80/tcp  ALLOW  Anywhere", "80,443/tcp ALLOW ...", "Nginx Full  ALLOW ..."."""
    for line in status.splitlines():
        to, sep, rest = line.partition(" ALLOW")
        if not sep or rest.lstrip().upper().startswith("OUT"):
            continue
        to = to.strip().lower().removesuffix(" (v6)")
        if proto == "tcp" and to in UFW_WEB_PROFILES.get(port, ()):
            return True
        ports, _, given = to.partition("/")
        if given not in ("", proto):
            continue
        if port in [p.strip() for p in ports.split(",")]:
            return True
        for span in ports.split(","):
            low, colon, high = span.partition(":")
            if colon and low.isdigit() and high.isdigit() and int(low) <= int(port) <= int(high):
                return True
    return False


def firewalld_zone(host: Host) -> str | None:
    """The zone of the interface the default route leaves by (the one visitors come in on); None: the default zone."""
    route = host.run(["ip", "route", "show", "default"], timeout=10)
    words = route.stdout.split() if route is not None and route.ok else []
    device = words[words.index("dev") + 1] if "dev" in words[:-1] else None
    if not device or not re.fullmatch(r"[A-Za-z0-9_.@:-]{1,32}", device):
        return None
    found = host.run(["firewall-cmd", f"--get-zone-of-interface={device.split('@')[0]}"], timeout=10)
    zone = found.stdout.strip() if found is not None and found.ok else ""
    return zone if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", zone) else None


def web_ports_closed(host: Host) -> tuple[str, list[str]] | None:
    """(firewall, ports it blocks among 80 and 443) for an active firewalld or ufw that blocks one of them."""
    from mas.platform import _firewall
    firewall = _firewall(host)
    if firewall == "firewalld":
        state = host.run(["firewall-cmd", "--state"], timeout=10)
        if state is None or state.stdout.strip() != "running":
            return None
        zone = firewalld_zone(host)
        listing = host.run(["firewall-cmd", "--list-all", *([f"--zone={zone}"] if zone else [])], timeout=10)
        if listing is None or not listing.ok:
            return None
        fields = {}
        for line in listing.stdout.splitlines():
            key, sep, value = line.strip().partition(":")
            if sep:
                fields[key.strip()] = value.split()
        services, ports = set(fields.get("services", [])), set(fields.get("ports", []))
        closed = [p for p, name in (("80", "http"), ("443", "https"))
                  if name not in services and f"{p}/tcp" not in ports]
    elif firewall == "ufw":
        status = host.run(["ufw", "status"], timeout=10)
        if status is None or not status.ok or "Status: active" not in status.stdout:
            return None
        closed = [p for p in ("80", "443") if not _ufw_allows(status.stdout, p)]
    elif firewall in ("iptables", "nftables"):
        rules = firewall_rules(host)
        if rules is None:
            return None
        closed = [p for p in ("80", "443") if not rules[1](int(p), "tcp")]
    else:
        return None
    return (firewall, closed) if closed else None


def check_firewall(host: Host) -> list[Check]:
    found = web_ports_closed(host)
    if found is None:
        return []
    firewall, closed = found
    if firewall == "firewalld":
        zone = firewalld_zone(host)
        flag = f" --zone={zone}" if zone else ""
        fix = (f"sudo firewall-cmd --permanent{flag} --add-service=http --add-service=https && sudo firewall-cmd --reload")
    elif firewall == "iptables":
        fix = "sudo iptables -I INPUT -p tcp -m multiport --dports 80,443 -j ACCEPT   # then save the rules"
    elif firewall == "nftables":  # its rules are the person's own file: said, never rewritten
        fix = NFT_FIX.format(ports=", ".join(closed))
    else:
        fix = "sudo ufw allow 80/tcp && sudo ufw allow 443/tcp"
    return [Check("error", "platform", f"The firewall blocks the web port{'s' if len(closed) > 1 else ''} "
                  f"{' and '.join(closed)}",
                  f"{firewall} is on and does not let visitors reach port {' and '.join(closed)}: the sites, and "
                  "Let's Encrypt's checks for new certificates, cannot get through.",
                  fix, action=None if firewall == "nftables" else "firewall-open-web", target=firewall)]


def quic_port_closed(host: Host) -> str | None:
    """The firewall (firewalld or ufw) that blocks UDP 443 while Mas serves HTTP/3, or None."""
    if "quic reuseport" not in (host.read_text("/etc/nginx/conf.d/mas-default-tls.conf") or ""):
        return None
    from mas.platform import _firewall
    firewall = _firewall(host)
    if firewall == "firewalld":
        state = host.run(["firewall-cmd", "--state"], timeout=10)
        if state is None or state.stdout.strip() != "running":
            return None
        zone = firewalld_zone(host)
        listing = host.run(["firewall-cmd", "--list-all", *([f"--zone={zone}"] if zone else [])], timeout=10)
        if listing is None or not listing.ok:
            return None
        fields = {}
        for line in listing.stdout.splitlines():
            key, sep, value = line.strip().partition(":")
            if sep:
                fields[key.strip()] = value.split()
        if "http3" in fields.get("services", []) or "443/udp" in fields.get("ports", []):
            return None
        return firewall
    if firewall == "ufw":
        status = host.run(["ufw", "status"], timeout=10)
        if status is None or not status.ok or "Status: active" not in status.stdout:
            return None
        return None if _ufw_allows(status.stdout, "443", "udp") else firewall
    if firewall in ("iptables", "nftables"):
        rules = firewall_rules(host)
        return None if rules is None or rules[1](443, "udp") else firewall
    return None


def iptables_allows(rules: str):
    """allows(port, proto) for the INPUT chain listed by `iptables -S`, or None when it lets everything in (an
    ACCEPT policy and no final DROP / REJECT). Read in order, following jumps to user chains: a rule accepting
    the port from anywhere before a rule dropping everything opens it."""
    chains: dict[str, list[list[str]]] = {}
    policy: dict[str, str] = {}
    for line in rules.splitlines():
        words = line.split()
        if len(words) >= 3 and words[0] == "-P":
            policy[words[1]] = words[2]
        elif len(words) >= 2 and words[0] in ("-A", "-N"):
            chains.setdefault(words[1], [])
            if words[0] == "-A":
                chains[words[1]].append(words[2:])

    def value(rule: list[str], *flags: str) -> str | None:
        for i, w in enumerate(rule[:-1]):
            if w in flags:
                return rule[i + 1]
        return None

    def ports_of(rule: list[str]) -> list[tuple[int, int]] | None:
        spec = value(rule, "--dport", "--destination-port", "--dports", "--destination-ports")
        if spec is None:
            return None
        out = []
        for item in spec.split(","):
            low, _, high = item.partition(":")
            if low.isdigit():
                out.append((int(low), int(high) if high.isdigit() else int(low)))
        return out

    def verdict(chain: str, port: int, proto: str, depth: int = 0) -> str | None:
        """ACCEPT / DROP decided in chain for a new connection from anywhere, or None (falls through)."""
        for rule in chains.get(chain, []):
            if "!" in rule or value(rule, "-s", "--source", "-i", "--in-interface") is not None:
                continue  # conditions this check does not weigh: a rule for some addresses or interfaces only
            if value(rule, "--state", "--ctstate") is not None and "NEW" not in (value(rule, "--state", "--ctstate") or ""):
                continue  # ESTABLISHED,RELATED: not a new visitor
            given = value(rule, "-p", "--protocol")
            if given not in (None, "all", proto):
                continue
            ports = ports_of(rule)
            if ports is not None and not any(lo <= port <= hi for lo, hi in ports):
                continue
            target = value(rule, "-j", "--jump", "-g", "--goto")
            if target in ("ACCEPT",):
                return "ACCEPT"
            if target in ("DROP", "REJECT"):
                return "DROP"
            if target in chains and depth < 5:
                found = verdict(target, port, proto, depth + 1)
                if found:
                    return found
        return None

    def drops(chain: str, depth: int = 0) -> bool:
        """A rule reachable from chain that drops new connections (a state rule without NEW does not)."""
        for rule in chains.get(chain, []):
            state = value(rule, "--state", "--ctstate")
            if state is not None and "NEW" not in state:
                continue
            target = value(rule, "-j", "--jump", "-g", "--goto")
            if target in ("DROP", "REJECT") or (target in chains and depth < 5 and drops(target, depth + 1)):
                return True
        return False

    if policy.get("INPUT", "ACCEPT") == "ACCEPT" and not drops("INPUT"):
        return None
    return lambda port, proto: (verdict("INPUT", port, proto) or policy.get("INPUT", "ACCEPT")) == "ACCEPT"


class _Unsure(Exception):
    """A rule this check cannot weigh decides: say nothing rather than something wrong."""


def nft_allows(ruleset: dict, skip_iptables: bool = False):
    """allows(port, proto) for the input hooks of an `nft -j list ruleset` (ip and inet tables, iptables-nft
    included), or None when nothing there drops new connections. Rules for some addresses or interfaces are not
    counted; a rule this check cannot read that accepts makes it answer "allowed" (nothing is reported)."""
    items = ruleset.get("nftables") if isinstance(ruleset, dict) else None
    if not isinstance(items, list):
        return None
    chains: dict[tuple, dict] = {}
    rules: dict[tuple, list] = {}
    sets: dict[tuple, list] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("chain"), dict):
            c = item["chain"]
            chains[(c.get("family"), c.get("table"), c.get("name"))] = c
        elif isinstance(item.get("rule"), dict):
            r = item["rule"]
            rules.setdefault((r.get("family"), r.get("table"), r.get("chain")), []).append(r.get("expr") or [])
        elif isinstance(item.get("set"), dict):
            st = item["set"]
            sets[(st.get("family"), st.get("table"), st.get("name"))] = st.get("elem") or []
    # the INPUT chain iptables-nft writes (table filter): read with `iptables -S` instead, which knows its matches
    bases = [k for k, c in chains.items() if c.get("hook") == "input" and k[0] in ("ip", "inet")
             and not (skip_iptables and k == ("ip", "filter", "INPUT"))]
    if not bases:
        return None

    def values(right, key) -> list | None:
        if isinstance(right, str) and right.startswith("@"):
            return sets.get((key[0], key[1], right[1:]))
        if isinstance(right, dict) and "set" in right:
            return right["set"] if isinstance(right["set"], list) else [right["set"]]
        return [right]

    def holds(found: list | None, wanted) -> bool:
        if found is None:
            raise _Unsure
        for v in found:
            if isinstance(v, dict) and "range" in v and isinstance(wanted, int):
                lo, hi = v["range"]
                if isinstance(lo, int) and isinstance(hi, int) and lo <= wanted <= hi:
                    return True
            elif isinstance(v, dict) and "elem" in v:
                if holds([v["elem"].get("val")], wanted):
                    return True
            elif v == wanted:
                return True
        return False

    def matches(expr: list, key, port: int, proto: str) -> bool | None:
        """True / False for a new connection to port/proto from anywhere; None: a condition not understood."""
        for e in expr:
            if not isinstance(e, dict):
                return None
            if "xt" in e and (e["xt"] or {}).get("name") == "comment":
                continue
            if "match" not in e:
                if "xt" in e:
                    return None
                continue
            m = e["match"]
            left, right, op = m.get("left") or {}, m.get("right"), m.get("op", "==")
            negate = op == "!="
            if op not in ("==", "!=", "in"):
                return None
            if "payload" in left:
                pl = left["payload"]
                if pl.get("field") == "dport" and pl.get("protocol") in ("tcp", "udp", "th"):
                    hit = holds(values(right, key), port) and pl["protocol"] in (proto, "th")
                elif pl.get("field") in ("saddr", "daddr") or pl.get("protocol") in ("ip", "ip6", "icmp", "icmpv6"):
                    return False  # some addresses only, or another protocol: not a visitor's new connection
                else:
                    return None
            elif "meta" in left:
                k = left["meta"].get("key")
                if k == "l4proto":
                    hit = holds(values(right, key), proto)
                elif k == "nfproto":
                    hit = holds(values(right, key), "ipv4")
                elif k in ("iif", "iifname", "iiftype"):
                    return False  # some interfaces only (lo, a private network)
                else:
                    return None
            elif "ct" in left and left["ct"].get("key") == "state":
                states = values(right, key) or []
                flat = [x for v in states for x in (v if isinstance(v, list) else [v])]
                hit = "new" in flat
            else:
                return None
            if hit == negate:
                return False
        return True

    def verdict(key, port: int, proto: str, depth: int = 0) -> str | None:
        for expr in rules.get(key, []):
            stmt = next((e for e in expr if isinstance(e, dict) and set(e) & {"accept", "drop", "reject", "jump",
                                                                            "goto", "return"}), None)
            if stmt is None:
                continue  # counter, log...: no decision
            found = matches(expr, key, port, proto)
            if found is False:
                continue
            if found is None:
                if "drop" in stmt or "reject" in stmt:
                    continue  # a drop not understood: not counted
                raise _Unsure
            if "accept" in stmt:
                return "accept"
            if "drop" in stmt or "reject" in stmt:
                return "drop"
            if "return" in stmt:
                return None
            target = (stmt.get("jump") or stmt.get("goto") or {}).get("target")
            sub = verdict((key[0], key[1], target), port, proto, depth + 1) if target and depth < 8 else None
            if sub is not None:
                return sub
            if "goto" in stmt:
                return None
        return None

    def drops_anything() -> bool:
        if any((chains[k].get("policy") or "accept") != "accept" for k in bases):
            return True
        return any(isinstance(e, dict) and ("drop" in e or "reject" in e)
                   for k, exprs in rules.items() if k[0] in ("ip", "inet")
                   and not (skip_iptables and k[1] == "filter" and k[0] == "ip") for expr in exprs for e in expr)

    if not drops_anything():
        return None

    def allowed(port: int, proto: str) -> bool:
        try:
            for k in bases:
                if (verdict(k, port, proto) or chains[k].get("policy") or "accept") == "drop":
                    return False
        except _Unsure:
            return True
        return True
    return allowed


def nft_ruleset_allows(host: Host):
    """allows(port, proto) for this server's nftables ruleset, with the rules iptables-nft wrote read through
    `iptables -S`; None when nothing there drops new connections (or nothing is readable)."""
    from mas.platform import _binary
    listing = host.run(["nft", "-j", "list", "ruleset"], timeout=10)
    if listing is None or not listing.ok:
        return None
    try:
        ruleset = json.loads(listing.stdout)
    except ValueError:
        return None
    legacy = None
    if _binary(host, "iptables"):
        rules = host.run(["iptables", "-S"], timeout=10)
        legacy = iptables_allows(rules.stdout) if rules is not None and rules.ok else None
    native = nft_allows(ruleset, skip_iptables=_binary(host, "iptables") is not None)
    if native is None and legacy is None:
        return None
    return lambda port, proto: all(f(port, proto) for f in (native, legacy) if f is not None)


NFT_FIX = ("add the rule to the input chain of /etc/nftables.conf (or the file your rules come from), for example "
           "`tcp dport {{ {ports} }} accept`, then `sudo nft -f /etc/nftables.conf`")


def firewall_rules(host: Host):
    """(firewall, allows(port, proto)) for an active firewalld or ufw, None otherwise (nothing to open)."""
    from mas.platform import _firewall
    firewall = _firewall(host)
    if firewall == "firewalld":
        state = host.run(["firewall-cmd", "--state"], timeout=10)
        if state is None or state.stdout.strip() != "running":
            return None
        zone = firewalld_zone(host)
        listing = host.run(["firewall-cmd", "--list-all", *([f"--zone={zone}"] if zone else [])], timeout=10)
        if listing is None or not listing.ok:
            return None
        ports: set[str] = set()
        for line in listing.stdout.splitlines():
            key, sep, value = line.strip().partition(":")
            if sep and key.strip() == "ports":
                ports.update(value.split())

        def allowed(port: int, proto: str) -> bool:
            for rule in ports:
                span, _, given = rule.partition("/")
                low, _, high = span.partition("-")
                if given == proto and low.isdigit() and int(low) <= port <= int(high if high.isdigit() else low):
                    return True
            return False
        return firewall, allowed
    if firewall == "ufw":
        status = host.run(["ufw", "status"], timeout=10)
        if status is None or not status.ok or "Status: active" not in status.stdout:
            return None
        return firewall, lambda port, proto: _ufw_allows(status.stdout, str(port), proto)
    if firewall == "iptables":
        listing = host.run(["iptables", "-S"], timeout=10)
        if listing is None or not listing.ok:
            return None
        allowed = iptables_allows(listing.stdout)
        return None if allowed is None else (firewall, allowed)
    if firewall == "nftables":
        allowed = nft_ruleset_allows(host)
        return None if allowed is None else (firewall, allowed)
    return None


def stack_published_ports(app: dict) -> list[tuple[int, str]]:
    """(host port, protocol) a ready-made service publishes to the internet (its web port stays on 127.0.0.1)."""
    try:
        from mas.stacks import StackManager
        template, spec = StackManager.template_of(app)
    except Exception:  # noqa: BLE001 - an unknown template publishes nothing we know of
        return []
    protocols = {p.name: p.protocol for p in template.ports}
    if template.id == "custom":  # "8080:80/udp" in its public ports
        from mas.stacks import PORT_SPEC_RE
        for item in str((spec.get("options") or {}).get("public_ports", "")).split(","):
            m = PORT_SPEC_RE.fullmatch(item.strip())
            if m:
                protocols[f"custom-{int(m.group(1))}"] = m.group(4) or "tcp"
    out = []
    for name, host_port in (spec.get("ports") or {}).items():
        try:
            port = int(host_port)
        except (TypeError, ValueError):
            continue
        proto = protocols.get(name, "tcp")
        for one in (("tcp", "udp") if proto in ("both", "tcp+udp", "tcp/udp") else (proto,)):
            if one in ("tcp", "udp") and 0 < port < 65536:
                out.append((port, one))
    return sorted(set(out))


def container_ports_skip_firewall(host: Host) -> bool:
    """True when the container engine publishes ports itself, past the host firewall. Docker and Podman forward a
    published port with NAT rules ahead of the INPUT chain that ufw, firewalld and iptables INPUT rules filter (and
    Docker adds a firewalld policy that lets it through): the firewall does not block them. Only Docker told not to
    touch iptables ("iptables": false in daemon.json) serves them through docker-proxy, which the firewall filters."""
    import json as _json
    try:
        config = _json.loads(host.read_text("/etc/docker/daemon.json") or "{}")
    except ValueError:
        return True
    return not (isinstance(config, dict) and config.get("iptables") is False)


def stack_ports_closed(host: Host, db) -> list[tuple[dict, list[tuple[int, str]], str]]:
    """(service, its published ports the firewall blocks, firewall) for every deployed ready-made service. Empty
    while the container engine publishes ports past the firewall (the usual case: see container_ports_skip_firewall)."""
    stacks = [a for a in db.list_apps() if a.get("mode") == "stack" and a.get("current_release")]
    if not stacks or container_ports_skip_firewall(host):
        return []
    rules = firewall_rules(host)
    if rules is None:
        return []
    firewall, allowed = rules
    out = []
    for app in stacks:
        closed = [(p, proto) for p, proto in stack_published_ports(app) if not allowed(p, proto)]
        if closed:
            out.append((app, closed, firewall))
    return out


def check_stack_firewall(host: Host, db) -> list[Check]:
    checks = []
    for app, closed, firewall in stack_ports_closed(host, db):
        listed = ", ".join(f"{p}/{proto}" for p, proto in closed)
        if firewall == "firewalld":
            zone = firewalld_zone(host)
            flag = f" --zone={zone}" if zone else ""
            fix = (f"sudo firewall-cmd --permanent{flag} " + " ".join(f"--add-port={p}/{proto}" for p, proto in closed)
                   + " && sudo firewall-cmd --reload")
        elif firewall == "iptables":
            fix = " && ".join(f"sudo iptables -I INPUT -p {proto} --dport {p} -j ACCEPT" for p, proto in closed) \
                + "   # then save the rules"
        elif firewall == "nftables":
            fix = "; ".join(NFT_FIX.format(ports=", ".join(str(p) for p, pr in closed if pr == proto))
                            .replace("tcp dport", f"{proto} dport") for proto in sorted({pr for _, pr in closed}))
        else:
            fix = " && ".join(f"sudo ufw allow {p}/{proto}" for p, proto in closed)
        checks.append(Check(
            "warning", "apps", f"{app['id']} cannot be reached from outside: the firewall blocks it",
            f"{firewall} is on and does not let in port{'s' if len(closed) > 1 else ''} {listed}, which this service "
            "publishes: players or clients outside the server cannot reach it.",
            fix, action=None if firewall == "nftables" else "firewall-open-ports", target=app["id"]))
    return checks


def check_http3_firewall(host: Host) -> list[Check]:
    firewall = quic_port_closed(host)
    if firewall is None:
        return []
    if firewall == "firewalld":
        zone = firewalld_zone(host)
        flag = f" --zone={zone}" if zone else ""
        fix = f"sudo firewall-cmd --permanent{flag} --add-port=443/udp && sudo firewall-cmd --reload"
    elif firewall == "iptables":
        fix = "sudo iptables -I INPUT -p udp --dport 443 -j ACCEPT   # then save the rules"
    elif firewall == "nftables":
        fix = NFT_FIX.format(ports="443").replace("tcp dport", "udp dport")
    else:
        fix = "sudo ufw allow 443/udp"
    return [Check("info", "platform", "HTTP/3 is blocked by the firewall",
                  f"nginx serves HTTP/3 (QUIC, faster on phones and lossy networks), but {firewall} does not let UDP "
                  "port 443 in: browsers stay on HTTP/2. Nothing is broken.",
                  fix, action=None if firewall == "nftables" else "firewall-open-http3", target=firewall)]


# Services that should never answer the internet. ``True``: no password by default (anyone reads and writes it all).
DATA_PORTS = {5432: ("PostgreSQL", False), 3306: ("MySQL / MariaDB", False), 6379: ("Redis", True),
              27017: ("MongoDB", True), 9200: ("Elasticsearch", True), 11211: ("Memcached", True),
              5984: ("CouchDB", False), 8086: ("InfluxDB", False), 2375: ("the Docker API", True),
              2379: ("etcd", True)}


def _public_address(address: str) -> bool:
    """Listening on every address, or on one reachable from the internet (not loopback, private or link-local)."""
    if address in ("0.0.0.0", "::", "*", ""):
        return True
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_global


def check_exposed_data(sockets: list[ListeningSocket]) -> list[Check]:
    """A database, a cache or the Docker API that listens on a public address: the most common way data leaks. Ports
    published by Docker (docker-proxy) go around ufw and firewalld, which then give a false sense of safety."""
    found: dict[int, list[str]] = {}
    for s in sockets:
        if s.port in DATA_PORTS and _public_address(s.address):
            found.setdefault(s.port, []).append(s.process or "?")
    out = []
    for port, procs in sorted(found.items()):
        name, open_by_default = DATA_PORTS[port]
        docker = any(p.startswith("docker-proxy") for p in procs)
        detail = (f"{name} listens on port {port} of every address, not only 127.0.0.1"
                  + (", through a port published by Docker, which ufw and firewalld do not filter" if docker else
                     " (a firewall rule may still block it, but one change is enough to open it)")
                  + (": with no password by default, anyone who reaches it reads and changes everything"
                     + (" and starts containers as root" if port == 2375 else "") if open_by_default else
                     ": its passwords are then guessed from the whole internet") + ".")
        fix = (f"publish it on the loopback only: \"127.0.0.1:{port}:{port}\" in the ports of its compose file"
               if docker else {
                   5432: "listen_addresses = 'localhost' in postgresql.conf, then restart PostgreSQL",
                   3306: "bind-address = 127.0.0.1 in the [mysqld] section, then restart the server",
                   6379: "bind 127.0.0.1 -::1 and protected-mode yes in redis.conf, then restart Redis",
                   27017: "net.bindIp: 127.0.0.1 in mongod.conf, then restart MongoDB",
                   2375: "remove -H tcp://0.0.0.0:2375 from dockerd (use the unix socket, or TLS on 2376)",
               }.get(port, f"make it listen on 127.0.0.1 only (port {port})"))
        out.append(Check("error" if open_by_default else "warning", "security",
                         f"{name[0].upper()}{name[1:]} is reachable from the internet", detail, fix))
    return out


def _kernel_key(release: str) -> list:
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", release)]


def reboot_needed(host: Host) -> str | None:
    """Why the server runs older code than installed (a new kernel), or None. Not in a container: its kernel is
    the host's, and /lib/modules there says nothing about it."""
    if in_container(host):
        return None
    if host.exists("/run/reboot-required") or host.exists("/var/run/reboot-required"):  # Debian, Ubuntu
        pkgs = (host.read_text("/run/reboot-required.pkgs") or host.read_text("/var/run/reboot-required.pkgs") or "")
        names = sorted({line.strip() for line in pkgs.splitlines() if line.strip()})
        return "updated packages ask for it" + (f" ({', '.join(names[:5])})" if names else "")
    res = host.run(["uname", "-r"], timeout=5)
    running = res.stdout.strip() if res is not None and res.ok else ""
    if not running or not re.fullmatch(r"[A-Za-z0-9._+~-]{1,100}", running):
        return None
    shape = re.sub(r"\d+", "#", running)  # 6.1.0-28-amd64: only kernels of the same kind (not -cloud-, -lts)
    installed = [k for k in host.listdir("/lib/modules") if re.sub(r"\d+", "#", k) == shape]
    newer = [k for k in installed if _kernel_key(k) > _kernel_key(running)]
    if newer:
        return f"kernel {max(newer, key=_kernel_key)} is installed, {running} still runs"
    return None


def auto_updates(host: Host, family: str) -> bool | None:
    """Are security updates installed by themselves? None: not known for this system."""
    if family == "debian":
        res = host.run(["apt-config", "dump", "APT::Periodic::Unattended-Upgrade"], timeout=10)
        if res is None or not res.ok:
            return None
        on = '"1"' in res.stdout and host.exists("/usr/bin/unattended-upgrade")
        from mas.platform import detect_init
        if on and detect_init(host) != "systemd":
            # sysvinit (Devuan): no apt-daily timer, cron runs the daily apt job (apt-compat) if cron is there
            return host.exists("/etc/cron.daily/apt-compat") and (host.exists("/usr/sbin/cron")
                                                                   or host.exists("/usr/sbin/crond"))
        return on
    if family == "rhel":
        def enabled(timer: str) -> bool:
            r = host.run(["systemctl", "is-enabled", timer], timeout=10)
            return r is not None and r.stdout.strip() == "enabled"
        if enabled("dnf-automatic-install.timer"):
            return True
        conf = "\n".join(host.read_text(p) or "" for p in AUTO_DNF_CONFS)
        applies = re.search(r"(?m)^\s*apply_updates\s*=\s*(yes|true|1|on)\s*$", conf) is not None
        return applies and (enabled("dnf5-automatic.timer") or enabled("dnf-automatic.timer"))
    if family == "suse":
        r = host.run(["systemctl", "is-enabled", "os-update.timer"], timeout=10)
        if r is None:
            return None
        return r.stdout.strip() == "enabled"
    if family == "alpine":
        daily = [f for d in ("daily", "weekly") for f in host.glob(f"/etc/periodic/{d}/*")]
        return any("apk upgrade" in (host.read_text(f, 65536) or "") for f in daily)
    return None


ARCH_STALE_DAYS = 30
PACMAN_STAMP = re.compile(r"^\[(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})")


def last_full_upgrade(host: Host) -> datetime | None:
    """When pacman last upgraded the whole system (`pacman -Syu`), from its log; the log's first line (the
    installation) when it never did. None: no log."""
    text = host.read_text("/var/log/pacman.log") or ""
    found = None
    for line in text.splitlines():
        stamp = PACMAN_STAMP.match(line)
        if stamp and (found is None or "starting full system upgrade" in line):
            try:
                found = datetime.strptime(f"{stamp.group(1)} {stamp.group(2)}", "%Y-%m-%d %H:%M").replace(
                    tzinfo=timezone.utc)
            except ValueError:
                continue
    return found


def check_arch_upgrade(host: Host, now: datetime | None = None) -> list[Check]:
    """Arch is rolling: nothing upgrades it unattended (a partial or blind upgrade breaks it), so the fixes of
    every package wait for the next `pacman -Syu`. Said when the last one is a month old."""
    last = last_full_upgrade(host)
    if last is None:
        return []
    days = ((now or datetime.now(timezone.utc)) - last).days
    if days < ARCH_STALE_DAYS:
        return []
    return [Check("warning", "platform", f"The server has not been upgraded for {days} days",
                  "Arch gets its security fixes only with a full upgrade, which nothing runs by itself (an unattended "
                  "one can break the system): the holes fixed since stay open here.",
                  "read https://archlinux.org/news/ for manual steps, then: sudo pacman -Syu")]


EMERGE_LINE = re.compile(r"^(\d{9,11}):\s+(.*)$")


def last_world_update(host: Host) -> datetime | None:
    """When an `emerge --update @world` last finished well, from /var/log/emerge.log; the log's first line (the
    installation) when none did. None: no log."""
    found = pending = None
    for line in (host.read_text("/var/log/emerge.log") or "").splitlines():
        m = EMERGE_LINE.match(line)
        if not m:
            continue
        when = datetime.fromtimestamp(int(m.group(1)), timezone.utc)
        found = found or when
        text = m.group(2)
        if text.startswith("*** emerge "):
            args = text.split()[2:]
            world = any(a in ("@world", "world") for a in args)
            update = "--update" in args or any(re.fullmatch(r"-[A-Za-z]*u[A-Za-z]*", a) for a in args)
            pending = when if world and update and "--pretend" not in args and not any(
                re.fullmatch(r"-[A-Za-z]*p[A-Za-z]*", a) for a in args) else None
        elif text.startswith("*** exiting successfully") and pending is not None:
            found, pending = pending, None
    return found


def check_gentoo_upgrade(host: Host, now: datetime | None = None) -> list[Check]:
    """Gentoo is rolling and built on the server: nothing updates it unattended, so the fixes wait for the next
    `emerge -uDN @world`. Said when the last one is a month old."""
    last = last_world_update(host)
    if last is None:
        return []
    days = ((now or datetime.now(timezone.utc)) - last).days
    if days < ARCH_STALE_DAYS:
        return []
    return [Check("warning", "platform", f"The server has not been upgraded for {days} days",
                  "Gentoo gets its security fixes when @world is updated, which nothing runs by itself: the holes "
                  "fixed since stay open here (glsa-check -l affected, from gentoolkit, lists them).",
                  "sudo emerge --sync && sudo emerge --ask --update --deep --newuse @world")]


XBPS_INSTALL_DATE = re.compile(rb"<key>install-date</key>\s*<string>(\d{4}-\d{2}-\d{2}) ")
# xbps keeps no log of upgrades: a day on which this many packages changed was an upgrade (or the installation).
XBPS_UPGRADE_PACKAGES = 10


def last_xbps_upgrade(host: Host) -> datetime | None:
    """Void: the last day many packages were installed or updated at once (``xbps-install -Su``, or the installation),
    from the install date xbps keeps for each package in its database. None: no database."""
    paths = sorted(host.glob("/var/db/xbps/pkgdb-*.plist"))
    data = host.read_bytes(paths[-1], 32 * 1024 * 1024) if paths else None
    if not data:
        return None
    days: dict[str, int] = {}
    for m in XBPS_INSTALL_DATE.finditer(data):
        day = m.group(1).decode()
        days[day] = days.get(day, 0) + 1
    busy = [d for d, n in days.items() if n >= XBPS_UPGRADE_PACKAGES] or sorted(days)[:1]
    if not busy:
        return None
    try:
        return datetime.strptime(max(busy), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def check_void_upgrade(host: Host, now: datetime | None = None) -> list[Check]:
    """Void is rolling: nothing upgrades it unattended, so the fixes of every package wait for the next
    `xbps-install -Su`. Said when the last one is a month old."""
    last = last_xbps_upgrade(host)
    if last is None:
        return []
    days = ((now or datetime.now(timezone.utc)) - last).days
    if days < ARCH_STALE_DAYS:
        return []
    return [Check("warning", "platform", f"The server has not been upgraded for {days} days",
                  "Void gets its security fixes only with a full upgrade, which nothing runs by itself: the holes "
                  "fixed since stay open here.",
                  "sudo xbps-install -Su   # twice when xbps updates itself first")]


AUTO_DNF_CONFS = ("/etc/dnf/dnf5-plugins/automatic.conf", "/etc/dnf/automatic.conf")


def check_updates(host: Host) -> list[Check]:
    from mas.platform import detect_init, family_of, parse_os_release
    out = []
    if why := reboot_needed(host):
        out.append(Check("warning", "platform", "The server needs a restart",
                         f"{why}: security fixes of the kernel only apply once it restarts. The sites are down for "
                         "the minute it takes; Mas and the apps start again by themselves.",
                         "sudo reboot   # at a quiet hour"))
    family = family_of(parse_os_release(host.read_text("/etc/os-release") or host.read_text("/usr/lib/os-release") or ""))
    if family == "arch":
        return out + check_arch_upgrade(host)
    if family == "gentoo":
        return out + check_gentoo_upgrade(host)
    if family == "void":
        return out + check_void_upgrade(host)
    init = detect_init(host)
    expected = {"alpine": ("openrc",), "debian": ("systemd", "sysvinit")}.get(family, ("systemd",))
    if init not in expected:
        return out
    if auto_updates(host, family) is False:
        tool, fix = {
            "debian": ("unattended-upgrades",
                       "sudo apt-get install unattended-upgrades && sudo dpkg-reconfigure -plow unattended-upgrades"
                       + (" && sudo apt-get install cron && sudo service cron start" if init == "sysvinit" else "")),
            "rhel": ("dnf-automatic",
                     "sudo dnf install dnf-automatic && sudo systemctl enable --now dnf-automatic-install.timer"),
            "suse": ("os-update", "sudo zypper install os-update, set UPDATE_CMD=security and REBOOT_CMD=none in "
                                  "/etc/os-update.conf, then sudo systemctl enable --now os-update.timer"),
            "alpine": ("a nightly apk upgrade", "a script in /etc/periodic/daily running apk update && apk upgrade, "
                                                "with crond started"),
        }[family]
        out.append(Check("warning", "platform", "Security updates are not installed automatically",
                         f"Without {tool}, a fixed security hole (OpenSSL, nginx, the kernel…) stays open until "
                         "someone updates the server by hand.", fix, action="updates-auto", target=family))
    return out


LOGROTATE_BINS = ("/usr/sbin/logrotate", "/usr/bin/logrotate", "/sbin/logrotate")


def check_deploy_watch(db) -> list[Check]:
    """Said once, quietly: someone turned off the automatic rollback of apps that crash after a deploy."""
    if db.get_setting("deploy:watch:off") != "1":
        return []
    if not any(a.get("mode") == "managed" and a.get("type") in ("node", "nextjs", "python") for a in db.list_apps()):
        return []
    return [Check("info", "platform", "Apps are not watched after a deploy",
                  "The automatic rollback is off: an app that passes its health check, then crashes in a loop or "
                  "stops answering, stays down until someone rolls it back.",
                  "Settings → Watch after a deploy, or: sudo mas deploy-watch on")]


def check_jobs(db) -> list[Check]:
    """A scheduled job whose last three runs failed: nightly reports, cleanups and syncs that stopped working
    quietly. An error, so the server alerts send it once."""
    from mas.jobs import Jobs
    jobs = Jobs(db, None)
    out = []
    for app in db.list_apps():
        if app.get("mode") != "managed":
            continue
        runs = [r for r in jobs.runs(app["id"]) if not r.get("skipped")]
        for job in jobs.jobs(app["id"]):
            mine = [r for r in runs if r.get("job") == job["id"]][-3:]
            if job.get("enabled") and len(mine) == 3 and not any(r.get("ok") for r in mine):
                last = (mine[-1].get("output") or "").strip().splitlines()[-1:] or [""]
                out.append(Check("error", "apps", f"Scheduled job {job['name']} of {app['id']} keeps failing",
                                 f"Its last 3 runs failed (exit code {mine[-1].get('exit_code')}). Last line: "
                                 f"{last[0][:200] or '(no output)'}",
                                 f"Open the app's page → Scheduled jobs → Recent runs, fix the command or the code, then "
                                 f"Run now (or: sudo mas jobs {app['id']} --run '{job['name']}')", target=app["id"]))
    return out


PODMAN_RESTART_DROPIN = "/etc/systemd/system/podman-restart.service.d/mas.conf"


def check_podman_restart(host: Host, db) -> list[Check]:
    """Podman has no daemon: nothing starts the containers again after a reboot but podman-restart.service, which
    older versions run for ``restart: always`` only, not the ``unless-stopped`` of Mas's services."""
    if not any(a.get("mode") == "stack" for a in db.list_apps()):
        return []
    from mas.platform import detect
    info = detect(host)
    if info.container_engine != "podman" or info.init != "systemd":
        return []
    res = host.run(["systemctl", "is-enabled", "podman-restart.service"])
    enabled = res is not None and res.stdout.strip() == "enabled"
    if enabled and host.exists(PODMAN_RESTART_DROPIN):
        return []
    return [Check("warning", "platform", "The services do not start again after a reboot (Podman)",
                  "Podman has no daemon: after a reboot only podman-restart.service starts containers again, and "
                  + ("it is off." if not enabled else "this version starts only those set to restart always, not "
                     "unless-stopped as Mas's services are.")
                  + " The mail server, game servers and Supabase would stay down until someone starts them.",
                  "Health → Start the services at boot", "podman-restart", "podman-restart.service")]


def check_logrotate(host: Host) -> list[Check]:
    """The logs of nginx (one per app, read for the statistics) must rotate, or they fill the disk: logrotate must be
    installed, have a rule for /var/log/nginx, and be started every day (Arch leaves logrotate.timer off; Alpine runs
    it from crond, which a minimal install may not start)."""
    from mas.platform import detect_init
    if not host.is_dir("/var/log/nginx") or in_container(host):
        return []
    title = "The logs of nginx are never rotated"
    from mas.logrotation import logrotate_covers_nginx
    if not logrotate_covers_nginx(host):  # Mas rotates them itself, once a day (mas.logrotation)
        return [Check("info", "platform", "Mas rotates the logs of nginx",
                      "No logrotate rule covers /var/log/nginx" + ("" if any(host.exists(b) for b in LOGROTATE_BINS)
                                                                    else " (logrotate is not installed)")
                      + ": once a day Mas renames each log to .1, compresses the older ones and keeps 14 days.",
                      "Nothing to do. To leave it to logrotate: add /etc/logrotate.d/nginx")]
    init = detect_init(host)
    if host.exists("/etc/cron.daily/logrotate"):
        return []  # cron runs it (where cron runs: every distribution starts it)
    if init != "openrc":  # systemd (the unit file must be there)
        if not any(host.exists(f"{d}/logrotate.timer") for d in ("/etc/systemd/system", "/usr/lib/systemd/system",
                                                                  "/lib/systemd/system")):
            return []
        res = host.run(["systemctl", "is-active", "logrotate.timer"])
        if res is not None and res.stdout.strip() not in ("active", ""):
            return [Check("warning", "platform", title, "logrotate.timer is off: logrotate never runs, the logs of "
                          "nginx grow until the disk is full.", "sudo systemctl enable --now logrotate.timer",
                          "logrotate-daily", "logrotate.timer")]
    elif init == "openrc" and host.exists("/etc/periodic/daily/logrotate"):
        if not host.exists("/etc/init.d/crond"):
            return [Check("warning", "platform", title, "crond is not installed: the daily tasks (logrotate among "
                          "them) never run, the logs of nginx grow until the disk is full.",
                          "sudo apk add busybox-openrc && sudo rc-update add crond default && sudo rc-service crond start")]
        res = host.run(["rc-service", "crond", "status"])
        if res is not None and not res.ok:
            return [Check("warning", "platform", title, "crond is not running: the daily tasks (logrotate among them) "
                          "never run, the logs of nginx grow until the disk is full.",
                          "sudo rc-update add crond default && sudo rc-service crond start", "logrotate-daily", "crond")]
    return []


def in_container(host: Host) -> bool:
    return any(host.exists(p) for p in ("/run/systemd/container", "/.dockerenv", "/run/.containerenv"))


def check_clock(host: Host) -> list[Check]:
    """A clock that nothing keeps on time drifts: two-factor codes stop matching, certificates and signed links
    look expired or not yet valid. Not in a container: the clock is the host's."""
    from mas.platform import detect_init
    if in_container(host):
        return []
    init = detect_init(host)
    if init == "openrc":
        return _check_clock_openrc(host)
    if init != "systemd":
        return []
    res = host.run(["timedatectl", "show"], timeout=10)
    if res is None or not res.ok:
        return []
    fields = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
    if fields.get("NTP") != "no":
        return []
    if fields.get("CanNTP") == "yes":
        return [Check("warning", "platform", "The clock is not kept on time",
                      "No time service runs: the clock drifts, and two-factor codes, certificates and signed links "
                      "fail once it is off by a minute or more.", "sudo timedatectl set-ntp true",
                      action="clock-ntp", target="ntp")]
    return [Check("warning", "platform", "The clock is not kept on time",
                  "No time service is installed: the clock drifts, and two-factor codes, certificates and signed "
                  "links fail once it is off by a minute or more.",
                  "Install chrony or systemd-timesyncd, then: sudo timedatectl set-ntp true")]


OPENRC_TIME_SERVICES = ("chronyd", "ntpd", "openntpd")  # chrony, busybox's ntpd (Alpine), OpenNTPD


def openrc_time_service(host: Host) -> tuple[bool, str | None]:
    """(a time service starts at boot, the one to turn on when none does) on OpenRC."""
    res = host.run(["rc-update", "show", "default"], timeout=10)
    if res is None or not res.ok:
        return True, None  # unknown: nothing said
    enabled = {line.split("|")[0].strip() for line in res.stdout.splitlines() if "|" in line}
    if enabled & set(OPENRC_TIME_SERVICES):
        return True, None
    return False, next((s for s in OPENRC_TIME_SERVICES if host.exists(f"/etc/init.d/{s}")), None)


def _check_clock_openrc(host: Host) -> list[Check]:
    running, available = openrc_time_service(host)
    if running:
        return []
    detail = ("No time service starts at boot: the clock drifts, and two-factor codes, certificates and signed "
              "links fail once it is off by a minute or more.")
    if available:
        return [Check("warning", "platform", "The clock is not kept on time", detail,
                      f"sudo rc-update add {available} default && sudo rc-service {available} start",
                      action="clock-ntp", target="ntp")]
    return [Check("warning", "platform", "The clock is not kept on time", detail,
                  "sudo apk add chrony && sudo rc-update add chronyd default && sudo rc-service chronyd start")]


def ssh_settings(host: Host) -> dict[str, str] | None:
    """The settings sshd really uses (``sshd -T``: every included file read, the first value kept), or None."""
    res = host.run(["sshd", "-T"], timeout=15)
    if res is None or not res.ok:
        return None
    out = {}
    for line in res.stdout.splitlines():
        key, _, value = line.strip().partition(" ")
        out.setdefault(key.lower(), value.strip().lower())
    return out


def root_has_ssh_key(host: Host) -> bool:
    keys = host.read_text("/root/.ssh/authorized_keys") or ""
    return any(re.match(r"(ssh-|ecdsa-|sk-)", line.strip()) for line in keys.splitlines())


def sshd_reads_dropins(host: Host) -> bool:
    conf = host.read_text("/etc/ssh/sshd_config") or ""
    return re.search(r"(?mi)^\s*Include\s+/etc/ssh/sshd_config\.d/\*\.conf\s*$", conf) is not None


def check_ssh(host: Host, sockets: list[ListeningSocket]) -> list[Check]:
    """Root reachable over SSH with a password is what bots guess all day long."""
    if not any((s.process or "").startswith("sshd") for s in sockets):
        return []
    conf = ssh_settings(host)
    if not conf or conf.get("permitrootlogin") != "yes" or conf.get("passwordauthentication") != "yes":
        return []
    detail = ("Anyone on the internet can try root's password over SSH, and bots do it all day long: one guessed "
              "password gives the whole server.")
    if root_has_ssh_key(host) and sshd_reads_dropins(host):
        return [Check("warning", "platform", "Root can sign in over SSH with a password",
                      detail + " Root already has an SSH key: refusing its password keeps that key working.",
                      "PermitRootLogin prohibit-password in /etc/ssh/sshd_config, then: sudo systemctl reload sshd",
                      action="ssh-root-keys-only", target="root")]
    return [Check("warning", "platform", "Root can sign in over SSH with a password",
                  detail + " Add your SSH key to root (or sign in with a user that has sudo) before refusing it.",
                  "ssh-copy-id root@this-server, then PermitRootLogin prohibit-password in /etc/ssh/sshd_config "
                  "and: sudo systemctl reload sshd")]


def check_stack_certificates(host: Host, config: Config, db) -> list[Check]:
    """Mail servers written before Mas mounted their own certificate only see /etc/letsencrypt whole: the private key
    of every site of the server, in a container that faces the internet."""
    from pathlib import PurePosixPath
    root = str(PurePosixPath(config.apps_dir).parent / "stacks")
    found = [a["id"] for a in db.list_apps() if a["mode"] == "stack"
             and "/etc/letsencrypt:/etc/letsencrypt" in (host.read_text(f"{root}/{a['id']}/docker-compose.yml") or "")]
    if not found:
        return []
    return [Check("warning", "security", "A mail server sees the private key of every site",
                  f"{', '.join(found)}: written by an older version, the container reads all of /etc/letsencrypt (the "
                  "keys of every site and of the Let's Encrypt account). Updating the service mounts its own "
                  "certificate only; the mail server restarts for a few seconds.",
                  "in the dashboard, open the service, then: Save and redeploy")]


def check_php_pools(host: Host, db) -> list[Check]:
    """PHP sites left in the server's shared pool: their code runs as the server's PHP user (www-data, apache…),
    the group that can read every other site's release."""
    from mas import phpfpm
    shared = [a["id"] for a in db.list_apps() if a.get("type") == "php" and a.get("mode") == "managed" and a.get("current_release")
              and not phpfpm.has_pool(host, a["id"])]
    if not shared:
        return []
    names = ", ".join(shared[:5]) + (" …" if len(shared) > 5 else "")
    if phpfpm.layout(host) is None:
        return [Check("warning", "platform", "PHP sites share the server's PHP user",
                      f"{names}: Mas does not know where this PHP-FPM keeps its pools, so these sites run in its shared "
                      "pool, as the user that can read the files of every other site (a hole in one PHP site exposes "
                      "the others).", "Install php-fpm from the distribution's packages (or Remi's), then deploy "
                      "these sites again: each gets a pool of its own")]
    return [Check("warning", "platform", "PHP sites share the server's PHP user",
                  f"{names}: deployed before Mas gave each PHP site a pool of its own, they still run as the server's "
                  "PHP user, which can read the files of every other site.", "Deploy them again (Apps → Deploy)")]


def disk_usage(host: Host, path: str) -> tuple[int, int, int, int] | None:
    """(total, free bytes, total inodes, free inodes) of the disk holding ``path``, or None."""
    try:
        st = os.statvfs(host.real(path))
    except OSError:
        return None
    return st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize, st.f_files, st.f_favail


DEPLOY_MIN_FREE = 1024 ** 3  # Deployer.MIN_FREE: under it a deploy is refused before it starts


def disk_paths(config: Config) -> tuple[str, ...]:
    """The folders whose disk matters: the system, the apps, Mas's data and backups, the containers' images and
    volumes (often a disk of their own). One that does not exist is skipped; two on the same disk count once."""
    stacks = str(PurePosixPath(config.apps_dir).parent / "stacks")
    return ("/", "/var", config.apps_dir, stacks, os.path.dirname(config.db_path), "/var/lib/docker",
            "/var/lib/containers")


def check_alerts_off(db) -> list[Check]:
    """Health is only seen when someone opens it: a disk that fills at night should reach a person first."""
    try:
        raw = json.loads(db.get_setting("hostalerts") or "null") or {}
    except ValueError:
        raw = {}
    if raw.get("enabled") and (raw.get("emails") or raw.get("webhook_sealed")):
        return []
    return [Check("info", "platform", "Nobody is told when the server needs attention",
                  "The server alerts are off: a disk that fills up, a service that stops, a certificate about to "
                  "expire or a sign-in from a new device are only seen here, when someone opens this page.",
                  "Settings → Server alerts: an address (or a webhook), then turn them on")]


def check_disk(host: Host, paths: tuple[str, ...] = ("/", "/var")) -> list[Check]:
    """A full disk stops everything at once (databases, uploads, deploys, logins): reported before it happens,
    with a cleanup of what can be made again (old logs, package caches, unused images)."""
    out, seen = [], set()
    for path in paths:
        usage = disk_usage(host, path)
        if usage is None:
            continue
        total, free, files, ffree = usage
        if (total, free) in seen or not total:
            continue
        seen.add((total, free))
        percent = round((total - free) * 100 / total)
        if percent >= 90 or free < 2 * DEPLOY_MIN_FREE:  # a big disk at 85% has room; a small one at 80% may not
            refused = " Deploys are refused already (a build needs 1 GB)." if free < DEPLOY_MIN_FREE else ""
            out.append(Check("error" if percent >= 95 or refused else "warning", "platform",
                             f"The disk is {percent}% full ({path})",
                             f"{free / 1024 ** 3:.1f} GB left.{refused} Once it is full, databases stop writing, uploads and "
                             "deploys fail and the sites go down. The cleanup only removes what can be made again: logs "
                             "older than 30 days (200 MB kept), the package cache, unused container images and build "
                             "cache.", "Clean up, then see Resources → What takes room on the disk",
                             action="disk-cleanup", target="root"))
        if files and ffree * 10 < files:
            out.append(Check("warning", "platform", f"Almost no file can be created anymore ({path})",
                             f"{100 - round(ffree * 100 / files)}% of the disk's inodes are used (many small files: "
                             "caches, sessions, node_modules): a full table stops every write even with free space.",
                             "Find the folder with the most files: sudo du --inodes -x / | sort -n | tail"))
    return out


def run_checks(host: Host, config: Config | None = None, dns: bool = True, public_ip: str | None = None,
               db=None) -> list[Check]:
    ctx = ScanContext(host, config or Config())
    sites = nginx_collector.collect(ctx)
    sockets = ports_collector.collect(ctx)
    lineages = load_lineages(host)
    front = None
    outdated: list[str] = []
    if db is not None:
        from mas.front import Front, outdated_files
        manager = Front(host, db)
        front = manager.get()
        outdated = outdated_files(manager) if front else []
    checks = check_nginx(host, sites, sockets, front) + check_certificates(host, sites, lineages) + check_memory(host) + check_oom(host)
    if front:
        checks += check_front(host, manager, front, sockets)
    if outdated:
        checks.append(Check(
            "error", "nginx", f"The sites of Mas on {front['server'].capitalize()} need rewriting (security update)",
            f"{', '.join(outdated[:5])}{' …' if len(outdated) > 5 else ''}: written before this version, they pass "
            "on the address a visitor claims (X-Real-IP), so the limits on sign-in attempts per address can be "
            "dodged. Writing them again takes a few seconds and changes nothing else.",
            fix=f"sudo mas front {front['server']}"))
    checks += check_platform(host) + check_firewall(host) + check_http3_firewall(host) + check_updates(host) + check_clock(host)
    checks += check_logrotate(host) + check_link_protection(host)
    checks += check_ssh(host, sockets) + check_disk(host, disk_paths(ctx.config)) + check_restore_copies(host, ctx.config)
    checks += check_removed_folders(host, ctx.config)
    checks += check_exposed_data(sockets)
    if db is not None:
        from mas.depaudit import checks_from
        checks += check_alerts_off(db)
        checks += check_renewal(host, db) + check_backups(db) + checks_from(db) + check_tokens(db) + check_accounts(db) + check_php_pools(host, db)
        checks += check_stack_certificates(host, ctx.config, db) + check_podman_restart(host, db) + check_deploy_watch(db) + check_jobs(db)
        checks += check_stack_firewall(host, db)
    if dns:
        names = {n for s in sites for n in s.names} | {d for lin in lineages for d in lin.domains}
        checks += check_dns(names, public_ip or ctx.config.public_ip)
    order = {"error": 0, "warning": 1, "info": 2}
    return sorted(checks, key=lambda c: (order[c.level], c.category, c.title))
