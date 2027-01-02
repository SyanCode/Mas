"""HTTP API and static dashboard. Listens on 127.0.0.1 only; nginx terminates TLS."""

from __future__ import annotations

import asyncio
import functools
import hmac
import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from typing import Literal

from pydantic import BaseModel, Field

from mas.bodylimit import DEFAULT_LIMIT as BODY_LIMIT, STREAMED as STREAMED_ROUTES, BodyLimit
from mas import preview as preview_mod
from mas import __version__, advisor as advisor_mod, ai as ai_mod, claudelogin as claudelogin_mod, api_advisor, robot as robot_mod, agent_apps, api_builds, api_cluster, cms_backup, mcp_endpoint, api_cms, api_maintenance, api_projects, api_resources, api_seo, api_shares, shares as shares_mod, api_deploy, api_dns, api_stacks, api_supabase, auth, masclient, runtime
from mas import api_gitlab, gitlab as gitlab_mod
from mas import api_jobs
from mas.webhook_guard import WebhookGuard
from mas.buildhost import BuildHost
from mas.builds import Builds
from mas.jobs import Jobs
from mas.actions import CONFIRM_ACTIONS, ActionError, available_actions, nginx_reload, run_action
from mas.appdb import AppDatabases
from mas import lan
from mas.cluster import Cluster
from mas.resources import Resources
from mas.deploy import Deployer, PendingEnvError
from mas.github import GitHubApp
from mas.cms import CmsError, CmsManager
from mas.restartall import RestartAll, RestartError
from mas import cookies as cookies_mod
from mas import redact as redact_mod
from mas import stacks as stacks_mod
from mas import csp as csp_mod
from mas.compliance import Compliance
from mas import profile as profile_mod
from mas.autopilot import Autopilot
from mas import auditsyslog, logrotation, renewal, selfbackup
from mas.envcrypt import EnvError
from mas.offsite import Offsite, OffsiteError
from mas import webauthn
from mas.hostalerts import HostAlerts, device_key, known_device
from mas.depaudit import OSV, DepAudit
from mas.depupdate import DepUpdater, UpdateError as DepUpdateError
from mas.notify import NotifyError, Notifier
from mas.uptime import Uptime
from mas import goals as goals_mod
from mas.geo import Geo
from mas.sitestats import SiteStats, service_target
from mas.usage import Usage
from mas import removesite
from mas import mailfilters
from mas.maintenance import Maintenance
from mas.seoengine import SeoEngine
from mas.siterules import SiteRules
from mas.clusterupdate import ClusterUpdate
from mas.webupdate import UpdateError, Updater, github_fetch
from mas.projects import Projects, project_env
from mas.stack_backups import StackBackups
from mas.kept_backups import KeptBackups
from mas.stacks import StackManager
from mas.supabase import SupabaseManager
from mas.config import Config, load_config
from mas.db import EDITOR_ROLES, VIEWER_ROLE, Database
from mas.host import Host
from mas.proxytrust import ProxyTrust
from mas.logs import get_logs
from mas.models import Service, ServiceType
from mas.state import Scanner

log = logging.getLogger(__name__)

COOKIE = "mas_session"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
VIEW_AS_HEADER = "x-mas-view-as"  # id of the editor an administrator previews the CMS as (read only)
IDLE_AFTER = 180   # seconds without a dashboard request: the dashboard is closed
IDLE_SCAN = 300    # full scan interval meanwhile
TRIM_EVERY = 600   # seconds between two returns of freed memory to the system
INDEX_TXT_RE = re.compile(r"(?:/[A-Za-z0-9._~-]+)*/index\.txt")  # a page's data file, on this site only


def release_memory() -> None:
    """A full garbage collection, then glibc's malloc_trim: Python keeps freed memory in its arenas otherwise, and a
    long-running Mas would slowly grow after each scan, audit or build log it read."""
    import ctypes
    import gc
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):  # not glibc (musl, macOS): nothing to trim
        pass
SECURITY_HEADERS = {
    "X-Frame-Options": "SAMEORIGIN",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy": csp_mod.LOOSE,  # pages of the dashboard get the strict one (mas.csp)
}


# -- request bodies ----------------------------------------------------------


class LoginBody(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=1024)
    otp: str | None = Field(default=None, max_length=16)


class TokenBody(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    write: bool = False
    scope: Literal["read", "write", "create"] | None = None  # wins over ``write``
    days: int = Field(default=90, ge=0, le=3650)  # 0: never expires
    apps: list[str] | None = Field(default=None, max_length=100)  # limited to these apps; empty/None: every app
    ips: list[str] | None = Field(default=None, max_length=50)  # usable only from these addresses/networks
    password: str = Field(max_length=1024)
    code: str | None = Field(default=None, max_length=16)


class McpBody(BaseModel):
    enabled: bool | None = None
    # Repositories a "create" token may turn into apps: "Owner/Repo" or "Owner/*". Empty: none.
    allowed_repos: list[str] | None = Field(default=None, max_length=200)


class SignupBody(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=1024)
    code: str | None = Field(default=None, max_length=200)
    invite: str | None = Field(default=None, max_length=100)  # token of a one-time link


class SignupSettings(BaseModel):
    open: bool
    code: str = Field(default="", max_length=200)


class PatchService(BaseModel):
    type: ServiceType | None = None  # None (explicit) = back to auto-detection
    display_name: str | None = Field(default=None, max_length=100)
    notes: str | None = Field(default=None, max_length=4000)


class PasswordBody(BaseModel):
    current: str = Field(max_length=1024)
    new: str = Field(max_length=1024)


class PasswordOnly(BaseModel):
    password: str = Field(max_length=1024)
    code: str | None = Field(default=None, max_length=16)  # required when 2FA is already on


class PasskeyFinish(BaseModel):
    challenge: str = Field(max_length=100)
    name: str = Field(default="", max_length=60)
    response: dict


class PasskeyLogin(BaseModel):
    challenge: str = Field(max_length=100)
    id: str = Field(max_length=1400)
    response: dict


class CodeBody(BaseModel):
    code: str = Field(max_length=16)


class DisableTotpBody(BaseModel):
    password: str = Field(max_length=1024)
    code: str = Field(max_length=16)


class RemoveSiteBody(BaseModel):
    delete_certificate: bool = False


class RestartAllBody(BaseModel):
    skip: list[str] = Field(default_factory=list, max_length=500)


NO_STATS = {"days": [], "totals": None, "top_pages": [], "since": None, "tracked_since": None}


@dataclass
class SessionInfo:
    token_hash: str
    user_id: int
    username: str
    csrf: str
    totp_enabled: bool
    role: str = "admin"
    scope: str | None = None  # API token: read | write | create; None for a dashboard session
    token_id: int | None = None
    apps: tuple[str, ...] | None = None  # API token limited to these apps; None: every app
    viewed_by: str | None = None  # "view as": the administrator looking through this account (read only)


def default_web_dir(config: Config) -> Path | None:
    candidates = [Path(config.web_dir)] if config.web_dir else []
    candidates += [Path(config.src_dir) / "web" / "out", Path(__file__).resolve().parent.parent / "web" / "out"]
    return next((p for p in candidates if (p / "index.html").is_file()), None)


def service_payload(svc: Service, apps: list[dict] | None = None, apps_dir: str = "/srv/mas/apps") -> dict:
    data = svc.model_dump(mode="json")
    data["app"] = runtime.app_for(svc, apps, apps_dir) if apps is not None else None
    data["actions"] = available_actions(svc)
    data["confirm_actions"] = sorted(CONFIRM_ACTIONS & set(data["actions"]))
    return data


def create_app(
    host: Host | None = None,
    config: Config | None = None,
    db: Database | None = None,
    background: bool = True,
    web_dir: Path | None = None,
    ovh_opener=None,  # tests: fake OVH API
    cluster_opener=None,  # tests: calls to the other Mas servers
    search_opener=None,  # tests: fake Google Search Console, Bing Webmaster Tools and IndexNow
    seo_fetch=None,  # tests: pages of the site as the SEO look sees them
    update_fetch=None,  # tests: what the official repository has
    osv_fetch=None,  # tests: the OSV vulnerability database
    dep_runner=None,  # tests: npm when upgrading dependencies
) -> FastAPI:
    host = host or Host()
    config = config or load_config(host)
    db = db or Database(config.db_path)
    if db.audit_sink is None:  # each audit line also in the system log when asked (mas.auditsyslog)
        auditsyslog.attach(db, config)
    scanner = Scanner(host, config, db)
    # evict: a flood of fresh addresses makes room by forgetting the oldest ones, never shuts the door on everyone
    # (the administrator included); the network limit below still bounds a flood from one provider block.
    ip_limiter = auth.RateLimiter(max_hits=10, window_seconds=15 * 60, evict=True)
    login_net_limiter = auth.RateLimiter(max_hits=60, window_seconds=15 * 60, evict=True)
    user_limiter = auth.RateLimiter(max_hits=5, window_seconds=15 * 60, evict=True)
    # Never evicted, keyed by the id of an existing account: a flood of made-up names cannot push an account's
    # count out (as it can in user_limiter, which every name typed reaches). Bounded by the number of accounts.
    account_limiter = auth.RateLimiter(max_hits=5, window_seconds=15 * 60)
    # The password or code asked again on a signed-in route: its own counts, which no name typed in the sign-in
    # form can reach (a name "session-password:1" would lock the owner out of changing their password).
    recheck_limiter = auth.RateLimiter(max_hits=5, window_seconds=15 * 60)
    signup_limiter = auth.RateLimiter(max_hits=5, window_seconds=3600, evict=True)
    signup_net_limiter = auth.RateLimiter(max_hits=20, window_seconds=3600, evict=True)  # one /24 or /48 at most
    token_limiter = auth.RateLimiter(max_hits=20, window_seconds=15 * 60, evict=True)  # wrong API tokens, per IP
    session_ttl = config.session_hours * 3600
    # "__Host-" cookies are only accepted over HTTPS, for this exact host, path "/":
    # a sibling sub-domain cannot plant or overwrite the session.
    cookie_name = f"__Host-{COOKIE}" if config.cookie_secure else COOKIE

    # Nobody on the dashboard for a few minutes: the full scan slows down (it reads /proc, ss, docker,
    # systemd and nginx). Coming back wakes it up at once.
    activity = {"at": time.monotonic(), "wake": asyncio.Event()}

    trimmed = [time.monotonic()]

    async def jobs_loop() -> None:
        """Scheduled jobs of the apps (mas.jobs): checked several times a minute, each minute handled once."""
        while True:
            try:
                # another server took this one's place: it runs the jobs too, except those of the apps that stayed here
                await asyncio.to_thread(lambda: jobs.tick(
                    [a for a in db.list_apps() if not cluster.superseded() or cluster.local_data(a)]))
            except Exception:
                log.exception("scheduled jobs failed")
            await asyncio.sleep(15)

    async def builds_loop() -> None:
        """GitHub Actions jobs (mas.builds): at once when GitHub announces one, otherwise every few seconds."""
        last = -1e9
        while True:
            if builds.wake.is_set() or time.monotonic() - last >= 6:
                builds.wake.clear()
                last = time.monotonic()
                try:
                    await asyncio.to_thread(builds.tick)
                except Exception:
                    log.exception("builds failed")
            await asyncio.sleep(1)

    async def seo_loop() -> None:
        """The SEO engine apart from the rest: a look at a site takes minutes, uptime checks must not wait for it."""
        while True:
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(seo_engine.tick)
            except Exception:
                log.exception("SEO engine failed")

    async def scan_loop() -> None:
        last_scan = -1e9
        try:  # the per-site log the statistics of the services read
            await asyncio.to_thread(deployer.ensure_nginx_maps)
        except Exception:
            log.exception("nginx maps not written")
        try:  # HTTPS for an unknown name refused, without showing the certificate of a site
            await asyncio.to_thread(deployer.ensure_default_tls)
        except Exception:
            log.exception("default HTTPS server not written")
        try:  # releases of proxied apps deployed before: nginx's group taken back once
            await asyncio.to_thread(deployer.close_existing_releases)
        except Exception:
            log.exception("releases not closed")
        try:  # robots.txt and sitemaps written by an earlier version: nginx could not read them (403)
            await asyncio.to_thread(site_rules.heal)
        except Exception:
            log.exception("site files not opened to nginx")
        last_audit_prune = -1e9
        while True:
            if config.audit_days > 0 and time.monotonic() - last_audit_prune >= 86400:
                last_audit_prune = time.monotonic()
                try:  # bots failing to sign in from many addresses add lines for ever otherwise
                    cutoff = datetime.fromtimestamp(time.time() - config.audit_days * 86400, timezone.utc)
                    await asyncio.to_thread(db.prune_audit, cutoff.isoformat(timespec="seconds"))
                except Exception:
                    log.exception("audit log pruning failed")
            idle = time.monotonic() - activity["at"] > IDLE_AFTER
            if time.monotonic() - last_scan >= (max(config.scan_interval, IDLE_SCAN) if idle else config.scan_interval):
                try:
                    await asyncio.to_thread(scanner.refresh)
                except Exception:
                    log.exception("background scan failed")
                last_scan = time.monotonic()
            try:
                await asyncio.to_thread(lambda: site_stats.refresh_all(scanner.result().services))
            except Exception:
                log.exception("site statistics failed")
            try:  # the other servers of the cluster: a silent one gets its copies moved
                await asyncio.to_thread(cluster.watch)
            except Exception:
                log.exception("cluster watch failed")
            try:  # copies kept out of nginx during a maintenance, the virtual address, new servers of the network
                await asyncio.to_thread(app.state.upkeep.enforce)
                await asyncio.to_thread(app.state.vip.tick)
                await asyncio.to_thread(app.state.finder.tick)
            except Exception:
                log.exception("cluster upkeep failed")
            try:  # the share of the visits each server gets follows its load
                await asyncio.to_thread(app.state.balancer.follow)
            except Exception:
                log.exception("load balancing shares failed")
            try:  # CMS entries whose publication date is reached
                await asyncio.to_thread(cms.run_due)
            except Exception:
                log.exception("scheduled CMS publications failed")
            try:  # sitemaps follow the entries
                await asyncio.to_thread(site_rules.tick)
            except Exception:
                log.exception("sitemaps failed")
            try:  # daily backups of the sites that asked for them
                await asyncio.to_thread(cms_backup.tick, db, cms)
            except Exception:
                log.exception("CMS backups failed")
            try:  # is each site answering?
                await asyncio.to_thread(uptime.tick)
            except Exception:
                log.exception("uptime checks failed")
            try:  # failed deployments and the weekly report
                await asyncio.to_thread(notifier.tick)
            except Exception:
                log.exception("notifications failed")
            try:  # disk, certificates and nginx: said once when it appears, once when it is gone
                await asyncio.to_thread(host_alerts.tick)
            except Exception:
                log.exception("host alerts failed")
            try:  # known vulnerabilities in the packages of the apps (OSV), daily and after each release
                await asyncio.to_thread(dep_audit.tick)
            except Exception:
                log.exception("dependency audit failed")
            try:  # ... and their upgrade: commit, deploy, undone if the release fails
                await asyncio.to_thread(dep_updater.tick)
            except Exception:
                log.exception("dependency upgrade failed")
            try:  # previews whose pull request closed while Mas did not hear about it
                await asyncio.to_thread(app.state.previews.sweep)
            except Exception:
                log.exception("preview sweep failed")
            try:  # the GitLab package of this server, every night when asked
                await asyncio.to_thread(app.state.gitlab_backup.tick)
            except Exception:
                log.exception("GitLab backup failed")
            try:  # GitLab copies of GitHub repositories, every half hour (and after each push)
                await asyncio.to_thread(app.state.mirror.tick)
            except Exception:
                log.exception("GitLab mirror failed")
            try:  # shared files that expired or reached their download limit
                await asyncio.to_thread(shares_mod.sweep, db)
            except Exception:
                log.exception("shares sweep failed")
            try:  # certificates renewed where the system has no timer, and served once renewed (mas.renewal)
                await asyncio.to_thread(renewal.tick, db, host)
            except Exception:
                log.exception("certificate renewal failed")
            try:  # the logs of nginx rotated once a day where logrotate does not do it (mas.logrotation)
                await asyncio.to_thread(logrotation.tick, db, host)
            except Exception:
                log.exception("log rotation failed")
            try:  # Mas's own backup, once a night
                made = await asyncio.to_thread(selfbackup.nightly, db, config)
                if made:
                    await asyncio.to_thread(offsite.upload, made)
                await asyncio.to_thread(offsite.verify_tick)  # once a week: the last copy is read back
            except Exception:
                log.exception("Mas backup failed")
            try:  # the apps deployed in the last minutes: back to the previous release if they crash in a loop
                await asyncio.to_thread(deployer.watch_tick)
            except Exception:
                log.exception("deploy watch failed")
            try:  # GDPR audit of the sites changed since the last one
                await asyncio.to_thread(compliance.tick)
            except Exception:
                log.exception("compliance audit failed")
            try:  # maintenances whose end time is reached
                await asyncio.to_thread(maintenance.tick)
            except Exception:
                log.exception("maintenance tick failed")
            try:  # instances follow the traffic, idle apps fall asleep
                await asyncio.to_thread(resources.tick)
            except Exception:
                log.exception("resources tick failed")
            try:  # Claude's proposals, when a token is connected
                await asyncio.to_thread(advisor.tick)
            except Exception:
                log.exception("advisor failed")
            try:  # the scheduled maintenance round of the robot
                admin = next((u["id"] for u in db.list_users() if u["role"] == "admin"), None)
                robot.tick(admin)
            except Exception:
                log.exception("robot schedule failed")
            try:  # the proposals of the advisor, applied one after the other when the autopilot is on
                autopilot.tick(next((u["id"] for u in db.list_users() if u["role"] == "admin"), None))
            except Exception:
                log.exception("autopilot failed")
            try:
                await asyncio.to_thread(supabase.auto_backup)
            except Exception:
                log.exception("Supabase backup failed")
            try:
                await asyncio.to_thread(stack_backups.auto_backup)
            except Exception:
                log.exception("service backups failed")
            try:
                await asyncio.to_thread(kept_backups.auto_backup)
            except Exception:
                log.exception("kept folder backups failed")
            if time.monotonic() - trimmed[0] >= TRIM_EVERY:  # give the memory freed since back to the system
                trimmed[0] = time.monotonic()
                await asyncio.to_thread(release_memory)
            activity["wake"].clear()
            try:
                await asyncio.wait_for(activity["wake"].wait(), timeout=max(10, config.scan_interval))
                last_scan = -1e9  # someone is back after a quiet while: scan now
            except asyncio.TimeoutError:
                pass

    github_cache: dict = {}

    def github_client() -> GitHubApp | None:
        if not config.github_app_id:
            return None
        pem = host.read_bytes(config.github_private_key_path)
        if not pem:
            return None
        key = (config.github_app_id, hash(pem))
        if github_cache.get("key") != key:
            github_cache.update(key=key, client=GitHubApp(config.github_app_id, pem))
        return github_cache["client"]

    deployer = Deployer(host, config, db, github_client, find_service=scanner.get,
                        on_change=lambda: scanner.refresh())
    from mas.front import Front
    deployer.front = Front(host, db, config)  # nginx behind Caddy or Apache, when set (mas front)
    supabase = SupabaseManager(host, config, db, deployer)
    appdb = AppDatabases(host, config, db, supabase, deployer, github_client)
    stacks = StackManager(host, config, db, deployer, opener=ovh_opener)
    stack_backups = StackBackups(stacks, keep=config.stacks_keep_backups)
    kept_backups = KeptBackups(deployer, keep=config.stacks_keep_backups)
    cms = CmsManager(db, github_client, deployer, Path(db.path).parent, supabase=supabase)
    geo = Geo(Path(db.path).parent)
    compliance = Compliance(db)
    app_state_compliance = compliance
    site_stats = SiteStats(host, config, db, find_service=scanner.get, geo=geo)
    notifier = Notifier(db, host, config, stats=site_stats, compliance=compliance)
    compliance.notifier = notifier
    host_alerts = HostAlerts(db, host, config, notifier, scanner)
    dep_audit = DepAudit(db, host, config, OSV(osv_fetch) if osv_fetch else None)
    offsite = Offsite(db, notifier)

    def post_check(target: dict, release_id: int, result: dict) -> None:
        """The audit as a check on the commit that was published (shown on GitHub next to the build)."""
        gh = deployer.client_for(target)  # GitHub: a check run; GitLab: a commit status
        release = db.get_release(release_id)
        if (gh is None or not release or not release.get("sha") or not target.get("repo")
                or not (target.get("installation_id") or target.get("source") == "gitlab")):
            return
        from mas.compliance import check_markdown
        previous = None
        history = db.compliance_history(target["id"], 2)
        if len(history) > 1:
            previous = {"score": history[1]["score"]}
        conclusion, title, summary = check_markdown(result, previous)
        gh.create_check_run(target["installation_id"], target["repo"], release["sha"], "Mas compliance", conclusion, title, summary)
    compliance.checks = post_check

    def post_deploy_status(target: dict, release: dict, live: bool) -> None:
        """The deployment as a check (GitHub) or a commit status (GitLab, shown in the merge request): live at
        which address, or why it failed. Needs Checks: write on the GitHub App; skipped silently without it."""
        if target.get("mode") != "managed" or target.get("replica_of") or not release.get("sha") or release.get("trigger") == "rollback":
            return
        if not target.get("repo") or not (target.get("installation_id") or target.get("source") == "gitlab"):
            return
        gh = deployer.client_for(target)
        if gh is None:
            return
        where = f"https://{target['domain']}" if target.get("domain") else target["id"]
        if live:
            title, conclusion = f"Live at {where}", "success"
        else:
            title, conclusion = f"Deployment failed: {(release.get('error') or 'see the log in Mas')[:200]}", "failure"
        gh.create_check_run(target.get("installation_id"), target["repo"], release["sha"], "Mas deploy", conclusion,
                            title, title)
    deployer.after_release.append(post_deploy_status)
    uptime = Uptime(db, notifier=notifier)
    cms.notifier = notifier
    def rolled_back(a: dict, note: str) -> None:
        """The site's people, and the administrators: a deploy undone on its own is news for both."""
        notifier.notify(a["id"], "deploy_failed", "Rolled back on its own", note, level="alert")
        host_alerts.event(f"{a['id']} rolled back on its own", f"{a['id']}: {note}.",
                          facts=[("App", a["id"]), ("Domain", a.get("domain") or "-")])

    deployer.on_watch = rolled_back

    def job_failed(a: dict, job: dict, run: dict) -> None:
        last = "\n".join((run.get("output") or "").splitlines()[-30:])
        code = "time limit reached" if run.get("exit_code") == 124 else \
            "could not start" if run.get("exit_code") is None else f"exit code {run['exit_code']}"
        notifier.notify(a["id"], "deploy_failed", f"Scheduled job failed: {job['name']}",
                        f"{job['name']} ({job['schedule']}) failed on {a['id']}: {code}.", level="alert",
                        facts=[("Job", job["name"]), ("Command", job["command"][:200]), ("Result", code),
                               ("Duration", f"{run.get('duration_s')} s")], pre=last, pre_title="End of the output")

    jobs = Jobs(db, deployer.run_job, on_failure=job_failed)
    cluster = Cluster(host, config, db, deployer, opener=cluster_opener) if cluster_opener else \
        Cluster(host, config, db, deployer)
    build_host = BuildHost(host, db)
    builds = Builds(db, cluster, build_host, github_client, announce=host_alerts.event)
    resources = Resources(host, config, db, deployer, cluster)
    resources.uptime = uptime  # its checks are not visits: apps set to sleep do fall asleep
    restart_all = RestartAll(host, config, db, deployer, scanner)

    def advisor_snapshot() -> dict:
        """What Claude is told about the server: statuses only, no log, no variable, no file, no credential."""
        from mas.health import run_checks
        services = [{"name": svc.display_name or svc.name, "type": svc.type.value, "manager": svc.manager.value,
                     "status": svc.status.value, "domains": svc.domains[:5],
                     "ssl_expires": svc.ssl_expires.date().isoformat() if svc.ssl_expires else None}
                    for svc in scanner.result().services][:120]
        try:
            checks = [{k: c.as_dict()[k] for k in ("level", "category", "title", "detail")}
                      for c in run_checks(host, config, dns=False, db=db)][:60]
        except Exception:  # noqa: BLE001 - a failing check must not block the advice
            checks = []
        apps = []
        for a in db.list_apps()[:80]:
            row = {"name": a.get("name") or a["id"], "type": a.get("type"), "domain": a.get("domain"), "mode": a.get("mode")}
            try:
                row["advice"] = [x["id"] for x in resources.advice(a)]
            except Exception:  # noqa: BLE001
                pass
            if a.get("domain"):
                last = compliance.latest(a["id"])
                if last:
                    row["compliance"] = {"score": last["score"], "verdict": last["verdict"], "counts": last["counts"],
                                         "blocking": [f["title"] for f in last["findings"] if f["level"] == "critical"][:8]}
                seo_last = json.loads(db.get_setting(f"seo_audit:{a['id']}") or "null")
                if seo_last:
                    row["seo"] = {k: seo_last[k] for k in ("score", "verdict") if k in seo_last}
            deps = dep_audit.latest(a["id"])
            if deps and deps.get("findings"):
                row["vulnerable_packages"] = [
                    {k: f[k] for k in ("name", "version", "direct", "severity", "upgrade_to")} for f in deps["findings"][:10]]
            apps.append(row)
        return {"version": __version__, "services": services, "health_checks": checks, "apps": apps}

    pool = ai_mod.AiPool(host, config, db)
    advisor = advisor_mod.Advisor(db, pool, advisor_snapshot)
    claude_login = claudelogin_mod.ClaudeLogin(host, str(Path(db.path).parent / "claude-login"))
    robot = robot_mod.Robot(db, pool, github_client, lambda token: masclient.MasClient(app, token, None))
    autopilot = Autopilot(db, robot, pool)
    usage = Usage(host, config, db, scanner, resources)
    resources.containers = usage.heavy_containers
    maintenance = Maintenance(host, config, db, deployer)
    site_rules = SiteRules(db, host, maintenance, cms)

    def seo_tell(key: str, title: str, text: str) -> None:
        if db.get_app(key):
            notifier.notify(key, "uptime", title, text, level="alert")
        host_alerts.event(f"{key}: {title}", text)

    seo_engine = SeoEngine(host, config, db, site_rules, resources, opener=search_opener, dns_opener=ovh_opener,
                           fetch=seo_fetch, tell=seo_tell)
    deployer.after_release.insert(0, seo_engine.changed)
    updater = Updater(host, config, db, update_fetch or github_fetch)
    projects = Projects(db, github_client)
    deployer.extra_env.append(lambda target: project_env(db, target))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 12 threads for the background work (asyncio would allow up to 32): each one keeps a database connection
        from concurrent.futures import ThreadPoolExecutor
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=12, thread_name_prefix="mas"))
        with db.tx() as c:  # a restart interrupts running deployments
            c.execute("UPDATE releases SET status = 'failed', error = 'interrupted (Mas restarted)' "
                      "WHERE status IN ('queued', 'building')")
            c.execute("UPDATE supabase SET status = 'failed', error = 'interrupted (Mas restarted)' "
                      "WHERE status = 'installing'")
        robot.recover()
        promoted = db.get_setting("cluster_promoted_deploys")
        if promoted:  # this server just became the primary: build its apps (nginx, certificates)
            db.set_setting("cluster_promoted_deploys", None)
            for app_id in json.loads(promoted):
                if db.get_app(app_id):
                    deployer.enqueue(app_id, "failover", "cluster")
        if background:
            try:  # an update may change how the Supabase site is rendered (Studio access)
                await asyncio.to_thread(supabase.refresh_vhost)
            except Exception:  # noqa: BLE001 - the dashboard must start anyway
                log.exception("could not refresh the Supabase nginx site")
        task = asyncio.create_task(scan_loop()) if background else None
        jobs_task = asyncio.create_task(jobs_loop()) if background else None
        seo_task = asyncio.create_task(seo_loop()) if background else None
        builds_task = asyncio.create_task(builds_loop()) if background else None
        lan_task = None
        if app.state.lan_port:  # calls between servers and pairing, on the private addresses (mas.lan)
            lan_task = asyncio.create_task(lan.serve_door(app, cluster, app.state.lan_port))
        mcp_stop = asyncio.Event()
        mcp_task = asyncio.create_task(mcp.run(mcp_stop))  # builds the MCP server on its first call only
        try:
            yield
        finally:
            mcp_stop.set()
            try:
                await asyncio.wait_for(mcp_task, 10)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                mcp_task.cancel()
            if lan_task:
                lan_task.cancel()
            if task:
                task.cancel()
            if jobs_task:
                jobs_task.cancel()
            if seo_task:
                seo_task.cancel()
            if builds_task:
                builds_task.cancel()

    app = FastAPI(title="Mas", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    @app.exception_handler(PendingEnvError)
    async def waiting_for_variables(_request: Request, exc: PendingEnvError) -> JSONResponse:
        """Any route that would build an app still waiting for its variables (see mas.agent)."""
        return JSONResponse({"detail": str(exc), "pending_env": exc.names}, status_code=409)

    app.state.scanner, app.state.db, app.state.host = scanner, db, host
    proxy_trust = ProxyTrust(host)
    mcp = mcp_endpoint.Endpoint(app, db, token_limiter, proxy_trust)
    app.state.cms = cms
    app.state.site_rules = site_rules
    app.state.seo_engine = seo_engine
    app.state.compliance = app_state_compliance
    app.state.notifier = notifier
    app.state.host_alerts = host_alerts
    app.state.offsite = offsite
    app.state.uptime = uptime
    app.state.advisor = advisor
    app.state.pool = pool
    app.state.claude_login = claude_login
    app.state.robot = robot
    app.state.autopilot = autopilot

    # -- middleware --------------------------------------------------------

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method not in SAFE_METHODS and request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.headers.get("host"):
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        if request.url.path.startswith("/api/") and request.cookies:
            if time.monotonic() - activity["at"] > IDLE_AFTER:
                activity["wake"].set()
            activity["at"] = time.monotonic()
        path = request.url.path
        if path in ("/cms/stats", "/cms/stats/"):
            # The statistics page moved: privacy blocklists (EasyPrivacy "/cms/stats/*") block every file under
            # that path, the page's script included, and left a black page. Old bookmarks and e-mails land here.
            query = request.url.query
            return RedirectResponse("/cms/audience/" + (f"?{query}" if query else ""), status_code=301)
        if INDEX_TXT_RE.fullmatch(path) and not request.headers.get("rsc") and "text/html" in request.headers.get("accept", ""):
            # A browser sent to the page's data file (after an update, a tab still running the old build falls back
            # to this address): show the page itself, freshly loaded, instead of the raw payload.
            query = "&".join(p for p in request.url.query.split("&") if p and not p.startswith("_rsc="))
            # only a path of this site: "//evil.example/index.txt" would send the browser to another one
            return RedirectResponse(path[:-len("index.txt")] + (f"?{query}" if query else ""), status_code=302)
        response = await call_next(request)
        if not path.startswith(("/api/", "/_next/static/", "/mcp")) and response.status_code < 400:
            response.headers.setdefault("Cache-Control", "no-cache")  # pages and their data files are revalidated
        if not path.startswith(("/api/", "/mcp")) and \
                response.headers.get("content-type", "").startswith("text/html") and \
                "content-security-policy" not in response.headers:
            # a page of the dashboard: only the inline scripts of this build run
            response.headers["Content-Security-Policy"] = await asyncio.to_thread(csp_mod.policy, static_dir, path)
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # -- dependencies ------------------------------------------------------

    def client_ip(request: Request) -> str:
        """The visitor's address: X-Real-IP only from the web server's own connection (mas.proxytrust)."""
        peer = request.client.host if request.client else None
        port = request.client.port if request.client else None
        return proxy_trust.client_ip(peer, port, request.headers.get("x-real-ip"), request.scope.get("server"))

    def any_session(request: Request) -> SessionInfo:
        """Any signed-in user, CMS editors included."""
        token = request.cookies.get(cookie_name)
        if not token:
            bearer = request.headers.get("authorization", "")
            if bearer[:7].lower() == "bearer " and bearer[7:].strip().startswith(auth.API_TOKEN_PREFIX):
                return token_session(request, bearer[7:].strip())
            raise HTTPException(401, "not authenticated")
        token_hash = auth.hash_token(token)
        row = db.get_session(token_hash)
        now = time.time()
        if row is None or row["expires_at"] < now:
            if row is not None:
                db.delete_session(token_hash)
            raise HTTPException(401, "session expired")
        db.touch_session(token_hash, min(now + session_ttl, row["created_at"] + 7 * 86400))
        session = SessionInfo(token_hash, row["user_id"], row["username"], row["csrf"], bool(row["totp_enabled"]),
                              row["role"])
        if request.method not in SAFE_METHODS:
            sent = request.headers.get("x-csrf-token", "")
            if not hmac.compare_digest(sent, session.csrf):
                raise HTTPException(403, "invalid CSRF token")
        if request.headers.get(VIEW_AS_HEADER):
            return view_as(request, session)
        return session

    def view_as(request: Request, admin: SessionInfo) -> SessionInfo:
        """An administrator sees the CMS exactly as an editor does: that account's rights, and nothing can change.

        Only from a dashboard session of an administrator (never an API token), only for editor accounts,
        and only for reading: the server answers every request with the editor's permissions."""
        if admin.role != "admin":
            raise HTTPException(403, "only administrators can view the dashboard as someone else")
        if request.method not in SAFE_METHODS:
            raise HTTPException(403, "preview as another person: read only")
        try:
            target = db.get_user_by_id(int(request.headers[VIEW_AS_HEADER]))
        except ValueError:
            target = None
        if target is None or target["role"] not in EDITOR_ROLES:
            raise HTTPException(404, "unknown editor")
        return SessionInfo(admin.token_hash, target["id"], target["username"], admin.csrf, bool(target["totp_secret"]),
                           target["role"], viewed_by=admin.username)

    def token_session(request: Request, token: str) -> SessionInfo:
        """Personal API token (scripts, MCP agents). No cookie, so no CSRF to check."""
        ip = client_ip(request)
        if token_limiter.blocked(ip):
            raise HTTPException(429, "too many attempts")
        row = db.use_api_token(auth.hash_token(token), ip)
        if row is None:
            token_limiter.hit(ip)
            raise HTTPException(401, "invalid API token")
        if not auth.token_ip_allowed(ip, row["ips"]):
            raise HTTPException(403, f"this API token cannot be used from {ip}")
        # the path the router uses (decoded, whole): request.url.path is cut at a %3F or %23 in it
        if not auth.api_token_allowed(request.scope["path"]):
            raise HTTPException(403, "not available with an API token")
        if row["scope"] not in ("write", "create") and request.method not in SAFE_METHODS:
            raise HTTPException(403, "read-only API token")
        limited = None
        if row["apps"]:
            try:
                limited = tuple(json.loads(row["apps"]))
            except ValueError:
                limited = ()  # unreadable: nothing rather than everything
            if not auth.token_app_allowed(request.scope["path"], request.method, list(limited)):
                raise HTTPException(403, f"this API token is limited to: {', '.join(limited) or 'nothing'}")
        return SessionInfo(f"token:{row['id']}", row["user_id"], f"{row['username']} (token {row['name']})",
                           "", bool(row["totp_enabled"]), row["role"], scope=row["scope"], token_id=row["id"],
                           apps=limited)

    def current_session(request: Request) -> SessionInfo:
        """Administrators only: every route that touches the server uses this one."""
        session = any_session(request)
        if session.role == "admin":
            return session
        if session.role == VIEWER_ROLE and auth.api_token_allowed(request.scope["path"]):
            if request.method in SAFE_METHODS:
                return session
            raise HTTPException(403, "read-only account")  # sees everything, changes nothing
        raise HTTPException(403, "administrators only")

    def find_service(service_id: str) -> Service:
        svc = scanner.get(service_id)
        if svc is None:
            raise HTTPException(404, f"unknown service {service_id}")
        return svc

    def profile_payload(u) -> dict:
        return {"display_name": u["display_name"], "nickname": u["nickname"], "bio": u["bio"],
                "has_avatar": bool(u["has_avatar"]), "avatar_v": u["avatar_v"] or 0}

    def session_payload(s: SessionInfo) -> dict:
        user = db.get_user_by_id(s.user_id)
        return {"username": s.username, "csrf": s.csrf, "totp_enabled": s.totp_enabled, "role": s.role,
                "version": __version__, "viewed_by": s.viewed_by, **(profile_payload(user) if user else {})}

    def avatar_response(user_id: int) -> Response:
        found = db.get_avatar(user_id)
        if found is None:
            raise HTTPException(404, "no picture")
        data, kind = found
        return Response(data, media_type=kind, headers={
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, max-age=86400"})

    # -- auth --------------------------------------------------------------

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True}  # unauthenticated: no version disclosure

    def sign_in_alert(*args) -> None:
        try:
            host_alerts.sign_in(*args)
        except Exception:  # noqa: BLE001 - an alert must never break or slow a sign-in
            log.exception("sign-in alert failed")

    @app.post("/api/login")
    def login(body: LoginBody, request: Request, response: Response) -> dict:
        ip, username = client_ip(request), body.username.strip().lower()
        agent = request.headers.get("user-agent")
        # Wrong passwords lock an account for 15 minutes, but only for the devices it never signed in from:
        # whoever knows an administrator's name must not keep them out. A known device (same network, same
        # browser) has its own count, and the per-address limit still applies to everyone.
        account = db.get_user(username)
        known = bool(account) and known_device(db, account["id"], ip, agent)
        # a known device's count is keyed by the account's id, in a space no typed name reaches ("admin|<net>|…"
        # typed as a name would otherwise be that very key)
        user_key = f"known:{account['id']}|{device_key(ip, agent)}" if known else f"login:{username}"
        # an existing account from a device it never signed in from: also counted where eviction cannot reach
        account_key = f"{account['id']}" if account and not known else None
        net = auth.network_key(ip)
        if ip_limiter.blocked(ip) or user_limiter.blocked(user_key) or login_net_limiter.blocked(net) \
                or (account_key and account_limiter.blocked(account_key)):
            raise HTTPException(429, "too many attempts, retry in 15 minutes")
        # Counted before the password is checked (it takes a while): parallel requests cannot all pass the check
        # above before the first wrong one is counted. A right one takes its count back.
        ip_limiter.hit(ip)
        user_limiter.hit(user_key)
        login_net_limiter.hit(net)
        if account_key:
            account_limiter.hit(account_key)
        try:
            user = auth.authenticate(db, username, body.password, body.otp)
        except auth.AuthError as exc:
            if exc.code == "otp_required":  # the password was right: the code comes next
                ip_limiter.undo(ip)
                user_limiter.undo(user_key)
                login_net_limiter.undo(net)
                if account_key:
                    account_limiter.undo(account_key)
            else:
                db.audit(username or "?", "login", False, detail=f"{exc.code} from {ip}")
            raise HTTPException(401, exc.code) from None
        ip_limiter.undo(ip)
        login_net_limiter.undo(net)
        user_limiter.reset(user_key)
        if account_key:
            account_limiter.reset(account_key)
        new = auth.create_session(db, user["id"], session_ttl, ip, agent)
        announce = functools.partial(sign_in_alert, user["id"], username, user["role"], ip, agent)
        if background:  # e-mail and webhook can take seconds: not on the way of the sign-in
            threading.Thread(target=announce, name="mas-sign-in-alert", daemon=True).start()
        else:
            announce()
        response.set_cookie(cookie_name, new.token, max_age=session_ttl, httponly=True,
                            secure=config.cookie_secure, samesite="strict", path="/")
        db.audit(username, "login", True, detail=f"from {ip}")
        return {"username": username, "csrf": new.csrf, "totp_enabled": bool(user["totp_secret"]),
                "role": user["role"], "version": __version__}

    # -- passkeys (mas.webauthn) --------------------------------------------

    passkey_challenges = webauthn.Challenges()  # sign-in: anyone may ask for one
    # Adding a passkey: an account's own, apart, so a flood of sign-in requests never pushes them out
    passkey_register_challenges = webauthn.Challenges()
    # every request for a sign-in challenge is counted (they cost nothing to ask for, and a flood would push
    # out the challenge of the administrator signing in at that moment)
    passkey_ip_limiter = auth.RateLimiter(max_hits=30, window_seconds=5 * 60, evict=True)
    passkey_net_limiter = auth.RateLimiter(max_hits=120, window_seconds=5 * 60, evict=True)
    HOST_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?::\d{1,5})?")

    def passkey_site(request: Request) -> tuple[str, str]:
        """(rp id, origin): the dashboard's own name, as the browser reached it."""
        host = request.headers.get("host", "").lower()
        if not HOST_RE.fullmatch(host):
            raise HTTPException(400, "passkeys need the dashboard's domain name (not an IP address)")
        name = host.rsplit(":", 1)[0] if ":" in host else host
        if name.replace(".", "").isdigit():
            raise HTTPException(400, "passkeys need the dashboard's domain name (not an IP address)")
        scheme = "https" if config.cookie_secure else request.url.scheme
        return name, f"{scheme}://{host}"

    def passkey_login_options(request: Request) -> dict:
        ip = client_ip(request)
        net = auth.network_key(ip)
        if ip_limiter.blocked(ip) or login_net_limiter.blocked(net) or passkey_ip_limiter.blocked(ip) \
                or passkey_net_limiter.blocked(net):
            raise HTTPException(429, "too many attempts, retry in 15 minutes")
        passkey_ip_limiter.hit(ip)
        passkey_net_limiter.hit(net)
        rp_id, origin = passkey_site(request)
        challenge = passkey_challenges.new("login", None, rp_id, origin)
        return {"challenge": challenge, "rpId": rp_id, "timeout": webauthn.CHALLENGE_TTL * 1000,
                "userVerification": "required", "allowCredentials": []}

    @app.post("/api/login/passkey/options")
    def login_passkey_options(request: Request) -> dict:
        return passkey_login_options(request)

    @app.post("/api/login/passkey")
    def login_passkey(body: PasskeyLogin, request: Request, response: Response) -> dict:
        ip, agent = client_ip(request), request.headers.get("user-agent")
        net = auth.network_key(ip)
        if ip_limiter.blocked(ip) or login_net_limiter.blocked(net):
            raise HTTPException(429, "too many attempts, retry in 15 minutes")
        ip_limiter.hit(ip)
        login_net_limiter.hit(net)
        try:
            pending = passkey_challenges.take(body.challenge, "login")
            key = db.get_passkey(body.id)
            if key is None or key["rp_id"] != pending.rp_id:
                raise webauthn.WebAuthnError("this passkey is not known here: sign in with your password, then add it")
            handle = body.response.get("userHandle")
            if handle and handle != webauthn.user_handle(key["user_id"]):
                raise webauthn.WebAuthnError("this passkey belongs to another account")
            count = webauthn.verify_assertion(body.response, pending, body.challenge, key["public_key"],
                                              key["sign_count"])
            if not db.use_passkey(key["id"], key["sign_count"], count):
                raise webauthn.WebAuthnError("this passkey was just used: try again")
        except webauthn.WebAuthnError as exc:
            db.audit("?", "login", False, detail=f"passkey: {exc} from {ip}"[:300])
            raise HTTPException(401, str(exc)) from None
        user = db.get_user_by_id(key["user_id"])
        if user is None:
            raise HTTPException(401, "this account does not exist anymore")
        ip_limiter.undo(ip)
        login_net_limiter.undo(net)
        new = auth.create_session(db, user["id"], session_ttl, ip, agent)
        announce = functools.partial(sign_in_alert, user["id"], user["username"], user["role"], ip, agent)
        if background:
            threading.Thread(target=announce, name="mas-sign-in-alert", daemon=True).start()
        else:
            announce()
        response.set_cookie(cookie_name, new.token, max_age=session_ttl, httponly=True,
                            secure=config.cookie_secure, samesite="strict", path="/")
        db.audit(user["username"], "login", True, detail=f"passkey {key['name']} from {ip}")
        return {"username": user["username"], "csrf": new.csrf, "totp_enabled": bool(user["totp_secret"]),
                "role": user["role"], "version": __version__}

    # Self-service sign-up for CMS editors, when an administrator opened it. A new account
    # is an editor with no site: it sees nothing until an administrator grants access.

    def signup_state() -> tuple[bool, str]:
        return db.get_setting("signup_open") == "1", db.get_setting("signup_code") or ""

    @app.get("/api/signup")
    def signup_info(invite: str | None = Query(None, max_length=100)) -> dict:
        is_open, code = signup_state()
        valid = bool(invite) and db.valid_invite(auth.hash_token(invite)) is not None
        return {"open": is_open, "code_required": is_open and bool(code), "invite": valid if invite else None}

    @app.post("/api/signup")
    def signup(body: SignupBody, request: Request, response: Response) -> dict:
        ip = client_ip(request)
        is_open, code = signup_state()
        invite_hash = auth.hash_token(body.invite) if body.invite else None
        if invite_hash is None and not is_open:
            raise HTTPException(403, "sign-up is closed")
        net = auth.network_key(ip)
        if signup_limiter.blocked(ip) or signup_net_limiter.blocked(net):
            raise HTTPException(429, "too many sign-ups from this address, retry later")
        signup_limiter.hit(ip)
        signup_net_limiter.hit(net)
        if invite_hash is not None:
            if db.valid_invite(invite_hash) is None:
                raise HTTPException(403, "this invitation link was already used or has expired")
        elif code and not hmac.compare_digest((body.code or "").strip().encode(), code.encode()):
            db.audit(body.username[:32] or "?", "signup", False, detail=f"wrong code from {ip}")
            raise HTTPException(403, "wrong invitation code")
        username = body.username.strip().lower()
        if not auth.USERNAME_RE.fullmatch(username):
            raise HTTPException(400, "username: 2-32 characters, lowercase letters, digits, . _ -")
        if problem := auth.check_password_strength(body.password):
            raise HTTPException(400, problem)
        if db.get_user(username):
            raise HTTPException(409, "this username is taken")
        invite = None
        if invite_hash is not None:  # consumed only once everything else is valid
            invite = db.consume_invite(invite_hash, username)
            if invite is None:
                raise HTTPException(403, "this invitation link was already used or has expired")
        role = invite["role"] if invite else "editor"
        try:
            user_id = db.create_user(username, auth.hash_password(body.password), role=role)
        except sqlite3.IntegrityError:  # taken by a sign-up at the same moment: the invitation stays usable
            if invite is not None:
                db.release_invite(invite["id"])
            raise HTTPException(409, "this username is taken") from None
        if invite and invite.get("access") is not None:  # permissions chosen site by site
            db.set_user_access(user_id, {a: p for a, p in invite["access"].items() if db.get_app(a)})
        elif invite:
            db.set_user_apps(user_id, [a for a in invite["apps"] if db.get_app(a)])
        db.audit(username, "signup", True,
                 detail=f"from {ip}" + (f", invited by {invite['created_by']}" if invite else ""))
        new = auth.create_session(db, user_id, session_ttl, ip, request.headers.get("user-agent"))
        response.set_cookie(cookie_name, new.token, max_age=session_ttl, httponly=True,
                            secure=config.cookie_secure, samesite="strict", path="/")
        return {"username": username, "csrf": new.csrf, "totp_enabled": False, "role": role,
                "version": __version__}

    @app.get("/api/signup/settings")
    def signup_settings(_: SessionInfo = Depends(current_session)) -> dict:
        is_open, code = signup_state()
        return {"open": is_open, "code": code}

    @app.put("/api/signup/settings")
    def set_signup_settings(body: SignupSettings, s: SessionInfo = Depends(current_session)) -> dict:
        if body.code.strip() and len(body.code.strip()) < 10:  # guessed from many addresses, a short one falls
            raise HTTPException(400, "the sign-up code: 10 characters at least")
        db.set_setting("signup_open", "1" if body.open else None)
        db.set_setting("signup_code", body.code.strip() or None)
        db.audit(s.username, "signup-settings", True,
                 detail=("open" if body.open else "closed") + (" with a code" if body.code.strip() else ""))
        return {"open": body.open, "code": body.code.strip()}

    @app.post("/api/logout")
    def logout(response: Response, s: SessionInfo = Depends(any_session)) -> dict:
        db.delete_session(s.token_hash)
        response.delete_cookie(cookie_name, path="/", secure=config.cookie_secure, httponly=True,
                               samesite="strict")
        return {"ok": True}

    @app.get("/api/session")
    def session(s: SessionInfo = Depends(any_session)) -> dict:
        return session_payload(s)

    # -- services ----------------------------------------------------------

    @app.get("/api/services")
    def list_services(_: SessionInfo = Depends(current_session)) -> dict:
        res = scanner.result()
        apps = db.list_apps()
        return {"scanned_at": res.scanned_at.isoformat(), "warnings": res.warnings,
                "services": [service_payload(s, apps, config.apps_dir) for s in res.services]}

    @app.get("/api/services/{service_id}")
    def get_service(service_id: str, _: SessionInfo = Depends(current_session)) -> dict:
        svc = find_service(service_id)
        return service_payload(svc, db.list_apps(), config.apps_dir) | {"history": db.history(service_id, 30)}

    @app.post("/api/scan")
    async def rescan(_: SessionInfo = Depends(current_session)) -> dict:
        res = await asyncio.to_thread(scanner.refresh, True)
        return {"scanned_at": res.scanned_at.isoformat(), "count": len(res.services), "warnings": res.warnings}

    @app.get("/api/services/{service_id}/logs")
    async def service_logs(service_id: str, lines: int = Query(200, ge=1, le=2000),
                           s: SessionInfo = Depends(current_session)) -> dict:
        svc = find_service(service_id)
        sources = await asyncio.to_thread(get_logs, host, svc, lines)
        if s.role != "admin" or s.token_id is not None:
            # Read-only accounts and API tokens never see the variables: a container or an app that prints its
            # environment (or a database that logs the password it received) would show them here. Every app's and
            # service's values are hidden, not only this one's, and anything shaped like a secret.
            hidden = await asyncio.to_thread(_all_secret_values)
            for source in sources:
                source.lines = [redact_mod.hide_log(stacks_mod.redact(line, hidden)) for line in source.lines]
        return {"sources": [src.as_dict() for src in sources]}

    def _all_secret_values() -> set[str]:
        from mas.deploy import secret_values
        values: set[str] = set()
        for one in db.list_apps():
            try:
                if one.get("mode") == "stack":
                    values |= stacks.secret_values(one)
                elif one.get("env"):
                    values |= secret_values(deployer.app_env(one))
            except Exception:  # noqa: BLE001 - an app whose variables cannot be read hides nothing more
                continue
        return values

    @app.get("/api/services/{service_id}/runtime")
    async def service_runtime(service_id: str, _: SessionInfo = Depends(current_session)) -> dict:
        """Memory, CPU, uptime, restarts, listening ports and links, read now."""
        svc = find_service(service_id)
        return await asyncio.to_thread(runtime.service_runtime, host, config, db, svc)

    @app.post("/api/services/{service_id}/actions/{action}")
    async def service_action(service_id: str, action: str, s: SessionInfo = Depends(current_session)) -> dict:
        svc = find_service(service_id)
        try:
            result = await asyncio.to_thread(run_action, host, svc, action)
        except ActionError as exc:
            db.audit(s.username, action, False, service_id, detail=str(exc))
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, action, result.ok, service_id, result.command, result.output)
        asyncio.get_running_loop().run_in_executor(None, scanner.refresh)
        return result.as_dict()

    @app.get("/api/services/{service_id}/mail-filters")
    async def mail_filters(service_id: str, _: SessionInfo = Depends(current_session)) -> dict:
        """Spam filter and per-mailbox filters of a docker-mailserver container (addresses only, never a hash)."""
        svc = find_service(service_id)
        try:
            server = await asyncio.to_thread(mailfilters.inspect, host, svc)
            return await asyncio.to_thread(mailfilters.status, host, server)
        except mailfilters.MailFilterError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.put("/api/services/{service_id}/mail-filters/{address}")
    async def set_mail_filters(service_id: str, address: str, body: dict,
                               s: SessionInfo = Depends(current_session)) -> dict:
        """Move spam to Junk and sort mail into folders. Rules only move mail: nothing is deleted or forwarded."""
        svc = find_service(service_id)
        try:
            server = await asyncio.to_thread(mailfilters.inspect, host, svc)
            res = await asyncio.to_thread(mailfilters.write, host, server, address, body)
        except mailfilters.MailFilterError as exc:
            db.audit(s.username, "mail-filters", False, service_id, detail=f"{address}: {exc}")
            raise HTTPException(400, str(exc)) from None
        f = res["filters"]
        db.audit(s.username, "mail-filters", True, service_id,
                 detail=f"{res['address']}: spam to Junk {'on' if f['spam_to_junk'] else 'off'}, {len(f['rules'])} rule(s)")
        return res

    @app.get("/api/services/{service_id}/stats")
    async def service_stats(service_id: str, days: int = Query(30, ge=7, le=365),
                            _: SessionInfo = Depends(current_session)) -> dict:
        """Visits per day of the site behind this service (nginx access logs, totals only)."""
        svc = find_service(service_id)
        target = service_target(svc, db.list_apps(), config.apps_dir)
        if target is None or not target.get("domain"):
            return {**NO_STATS, "reason": "no-domain"}
        report = await asyncio.to_thread(site_stats.report, target, days)
        return {**report, "shared_log": target.get("own_log") is False}

    @app.get("/api/apps/{app_id}/stats")
    async def app_stats(app_id: str, days: int = Query(30, ge=7, le=365),
                        _: SessionInfo = Depends(current_session)) -> dict:
        target = db.get_app(app_id)
        if target is None:
            raise HTTPException(404, "unknown app")
        if not target["domain"]:
            return {**NO_STATS, "reason": "no-domain"}
        return await asyncio.to_thread(site_stats.report, target, days)

    @app.get("/api/usage")
    async def usage_overview(_: SessionInfo = Depends(current_session)) -> dict:
        """Memory and CPU of everything on the server, grouped by app / project / service."""
        return await asyncio.to_thread(usage.overview)

    # -- restart every service at once, exactly as it was ------------------------

    @app.get("/api/restart-all")
    async def restart_all_plan(_: SessionInfo = Depends(current_session)) -> dict:
        if restart_all.state["running"]:
            return restart_all.status()
        return {**restart_all.status(), "plan": await asyncio.to_thread(restart_all.plan)}

    @app.post("/api/restart-all")
    def restart_all_start(body: RestartAllBody, s: SessionInfo = Depends(current_session)) -> dict:
        try:
            return restart_all.start(s.username, set(body.skip))
        except RestartError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get("/api/services/{service_id}/remove-site")
    def remove_site_check(service_id: str, _: SessionInfo = Depends(current_session)) -> dict:
        """Whether the nginx site of this service can be removed, and which certificates would go with it."""
        svc = find_service(service_id)
        try:
            files = removesite.check(host, svc)
        except removesite.RemoveError as exc:
            return {"possible": False, "reason": str(exc)}
        return {"possible": True, "files": files, "certificates": removesite.certificates(host, files)}

    @app.post("/api/services/{service_id}/remove-site")
    async def remove_site(service_id: str, body: RemoveSiteBody, s: SessionInfo = Depends(current_session)) -> dict:
        if body.delete_certificate and s.token_id is not None:  # certbot delete cannot be undone: a person does it
            raise HTTPException(403, "delete the certificate from the dashboard")
        svc = find_service(service_id)
        try:
            done = await asyncio.to_thread(removesite.remove, host, svc, body.delete_certificate)
        except removesite.RemoveError as exc:
            db.audit(s.username, "site-remove", False, service_id, detail=str(exc)[:500])
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "site-remove", True, service_id, detail="; ".join(done)[:500])
        await asyncio.to_thread(scanner.refresh)
        return {"done": done}

    @app.patch("/api/services/{service_id}")
    def patch_service(service_id: str, body: PatchService, s: SessionInfo = Depends(current_session)) -> dict:
        find_service(service_id)
        fields = {}
        sent = body.model_fields_set
        if "type" in sent:
            fields["type_override"] = body.type.value if body.type else None
        if "display_name" in sent:
            fields["display_name"] = (body.display_name or "").strip() or None
        if "notes" in sent:
            fields["notes"] = (body.notes or "").strip() or None
        if not fields:
            raise HTTPException(400, "nothing to update")
        db.set_meta(service_id, **fields)
        db.audit(s.username, "edit", True, service_id, detail=", ".join(f"{k}={v}" for k, v in fields.items()))
        if "type_override" in fields:
            scanner.refresh()
        else:
            scanner.reapply_meta()
        return service_payload(find_service(service_id))

    @app.post("/api/nginx/reload")
    async def reload_nginx(s: SessionInfo = Depends(current_session)) -> dict:
        result = await asyncio.to_thread(nginx_reload, host)
        db.audit(s.username, "nginx-reload", result.ok, None, result.command, result.output)
        if not result.ok:
            raise HTTPException(409, result.output)
        return result.as_dict()

    @app.get("/api/history")
    def history(limit: int = Query(100, ge=1, le=1000), _: SessionInfo = Depends(current_session)) -> list[dict]:
        return db.history(None, limit)

    # -- account -----------------------------------------------------------

    def require_password(s: SessionInfo, password: str):
        # Same budget as the login form: a stolen session cannot brute-force the password.
        key = f"session-password:{s.user_id}"
        if recheck_limiter.blocked(key):
            raise HTTPException(429, "too many attempts, retry in 15 minutes")
        recheck_limiter.hit(key)  # before the check: parallel guesses are all counted
        user = db.get_user_by_id(s.user_id)
        if not auth.verify_password(user["password_hash"], password):
            raise HTTPException(403, "wrong password")
        recheck_limiter.undo(key)
        return user

    def require_code(s: SessionInfo, user: dict, code: str | None) -> bool:
        """The second factor on a signed-in route, with the same budget as the sign-in form: a stolen session and
        password cannot try the six digits until one fits."""
        key = f"session-otp:{s.user_id}"
        if recheck_limiter.blocked(key):
            raise HTTPException(429, "too many attempts, retry in 15 minutes")
        recheck_limiter.hit(key)
        if not auth.verify_totp(db, user, code or ""):
            return False
        recheck_limiter.undo(key)
        return True

    @app.post("/api/account/password")
    def change_password(body: PasswordBody, s: SessionInfo = Depends(any_session)) -> dict:
        user = require_password(s, body.current)
        if problem := auth.check_password_strength(body.new):
            raise HTTPException(400, problem)
        db.update_user(user["id"], password_hash=auth.hash_password(body.new))
        db.delete_user_sessions(user["id"], keep=s.token_hash)
        # A token minted by whoever knew the old password must not outlive it.
        revoked = db.delete_user_api_tokens(user["id"])
        keys = db.delete_user_passkeys(user["id"])  # a passkey signs in without the password: added again after
        db.audit(s.username, "password-change", True,
                 detail=", ".join(x for x in (f"{revoked} API token(s) revoked" if revoked else "",
                                              f"{keys} passkey(s) removed" if keys else "") if x) or None)
        return {"ok": True, "tokens_revoked": revoked, "passkeys_removed": keys}

    # -- signed-in devices: every open session of the account, to sign one out (a lost laptop) ----------

    def session_id(token_hash: str) -> str:
        return token_hash[:16]  # a hash of the cookie: never usable as one

    def own_sessions(s: SessionInfo) -> list[dict]:
        if s.viewed_by:  # "view as": the administrator does not see an editor's devices
            raise HTTPException(403, "not available while viewing as someone else")
        return db.list_user_sessions(s.user_id)

    @app.get("/api/account/sessions")
    def sessions_list(s: SessionInfo = Depends(any_session)) -> list[dict]:
        return [{"id": session_id(r["token_hash"]), "created_at": r["created_at"], "last_seen": r["last_seen"],
                 "ip": r["ip"], "agent": r["agent"], "current": r["token_hash"] == s.token_hash}
                for r in own_sessions(s)]

    @app.delete("/api/account/sessions/{sid}")
    def sessions_revoke(sid: str, s: SessionInfo = Depends(any_session)) -> dict:
        found = next((r for r in own_sessions(s) if session_id(r["token_hash"]) == sid), None)
        if found is None:
            raise HTTPException(404, "unknown session")
        if found["token_hash"] == s.token_hash:
            raise HTTPException(400, "this is the session in use: sign out instead")
        db.delete_user_session(s.user_id, found["token_hash"])
        db.audit(s.username, "session-revoke", True, detail=f"from {found['ip'] or '?'}")
        return {"ok": True}

    @app.post("/api/account/sessions/others")
    def sessions_revoke_others(s: SessionInfo = Depends(any_session)) -> dict:
        count = len([r for r in own_sessions(s) if r["token_hash"] != s.token_hash])
        db.delete_user_sessions(s.user_id, keep=s.token_hash)
        db.audit(s.username, "session-revoke", True, detail=f"every other session ({count})")
        return {"ok": True, "signed_out": count}

    # -- profile: full name, nickname, about, picture -------------------------------------------------

    @app.get("/api/account/profile")
    def profile_get(s: SessionInfo = Depends(any_session)) -> dict:
        return {"username": s.username, **profile_payload(db.get_user_by_id(s.user_id))}

    @app.put("/api/account/profile")
    def profile_put(body: dict, s: SessionInfo = Depends(any_session)) -> dict:
        try:
            fields = profile_mod.clean_profile(body)
        except profile_mod.ProfileError as exc:
            raise HTTPException(400, str(exc)) from None
        if fields:
            db.update_profile(s.user_id, **fields)
            db.audit(s.username, "profile-update", True, detail=", ".join(fields))
        return {"username": s.username, **profile_payload(db.get_user_by_id(s.user_id))}

    @app.put("/api/account/avatar")
    def avatar_put(body: dict, s: SessionInfo = Depends(any_session)) -> dict:
        try:
            data, kind = profile_mod.parse_avatar(body.get("data_url"))
        except profile_mod.ProfileError as exc:
            raise HTTPException(400, str(exc)) from None
        db.set_avatar(s.user_id, data, kind)
        db.audit(s.username, "profile-picture", True, detail=f"{kind}, {len(data) // 1024} KB")
        return {"username": s.username, **profile_payload(db.get_user_by_id(s.user_id))}

    @app.delete("/api/account/avatar")
    def avatar_delete(s: SessionInfo = Depends(any_session)) -> dict:
        db.set_avatar(s.user_id, None, None)
        db.audit(s.username, "profile-picture", True, detail="removed")
        return {"username": s.username, **profile_payload(db.get_user_by_id(s.user_id))}

    @app.get("/api/account/avatar")
    def avatar_get(s: SessionInfo = Depends(any_session)) -> Response:
        return avatar_response(s.user_id)

    @app.get("/api/users/{user_id}/avatar")
    def user_avatar(user_id: int, _: SessionInfo = Depends(current_session)) -> Response:
        return avatar_response(user_id)

    @app.put("/api/users/{user_id}/profile")
    def user_profile_put(user_id: int, body: dict, s: SessionInfo = Depends(current_session)) -> dict:
        """An administrator names the accounts they created (the picture stays the owner's)."""
        target = db.get_user_by_id(user_id)
        if target is None:
            raise HTTPException(404, "unknown account")
        try:
            fields = profile_mod.clean_profile({k: v for k, v in body.items() if k in ("display_name", "nickname")})
        except profile_mod.ProfileError as exc:
            raise HTTPException(400, str(exc)) from None
        if fields:
            db.update_profile(user_id, **fields)
            db.audit(s.username, "profile-update", True, detail=f"{target['username']}: {', '.join(fields)}")
        return {"username": target["username"], **profile_payload(db.get_user_by_id(user_id))}

    @app.get("/api/self-backup")
    def self_backup_get(_: SessionInfo = Depends(current_session)) -> dict:
        return {"auto": selfbackup.auto_enabled(db), "directory": selfbackup.BACKUP_DIR,
                "backups": [{k: b[k] for k in ("name", "size", "modified")} for b in selfbackup.list_backups()]}

    @app.put("/api/self-backup")
    def self_backup_put(body: dict, s: SessionInfo = Depends(current_session)) -> dict:
        db.set_setting(selfbackup.AUTO, "1" if body.get("auto", True) else "0")
        db.audit(s.username, "mas-backup-config", True, detail="nightly " + ("on" if body.get("auto", True) else "off"))
        return self_backup_get(s)

    @app.post("/api/self-backup")
    async def self_backup_run(s: SessionInfo = Depends(current_session)) -> dict:
        """Back up now. The archive stays on the server (it holds the keys of the secrets): no download here."""
        try:
            path = await asyncio.to_thread(selfbackup.create, config)
        except (selfbackup.SelfBackupError, OSError) as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "mas-backup", True, detail=path.name)
        db.set_setting(selfbackup.FAILED, "")
        copied = await asyncio.to_thread(offsite.upload, path)
        return {"name": path.name, "offsite": bool(copied), **self_backup_get(s)}

    @app.get("/api/self-backup/remote")
    def offsite_get(_: SessionInfo = Depends(current_session)) -> dict:
        return {**offsite.settings(), "verified": offsite.verified(), "sample": offsite.sample(),
                "protection": offsite.protection()}

    @app.post("/api/self-backup/remote/verify")
    async def offsite_verify(s: SessionInfo = Depends(current_session)) -> dict:
        """Download the last copy, decrypt it and check it as a restore would."""
        try:
            await asyncio.to_thread(offsite.verify)
        except OffsiteError as exc:
            raise HTTPException(400, str(exc)) from None
        await asyncio.to_thread(offsite.verify_sample)  # one service backup too, recorded on its own
        return {**offsite.settings(), "verified": offsite.verified(), "sample": offsite.sample(),
                "protection": offsite.protection()}

    @app.put("/api/self-backup/remote")
    def offsite_put(body: dict, s: SessionInfo = Depends(current_session)) -> dict:
        try:
            result = offsite.configure(body)
        except OffsiteError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "mas-backup-config", True, detail="remote copy " + ("on" if result["enabled"] else "off"))
        return result

    @app.post("/api/self-backup/remote/key")
    def offsite_key(s: SessionInfo = Depends(current_session)) -> dict:
        """The recovery key of the remote copies: shown to an administrator (never to a token), every time audited."""
        try:
            key = offsite.reveal_key()
        except EnvError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "mas-backup-key", True, detail="recovery key shown")
        return {"key": key, **offsite.settings()}

    @app.post("/api/self-backup/remote/key/rotate")
    def offsite_key_rotate(s: SessionInfo = Depends(current_session)) -> dict:
        """A new recovery key for the next copies (the old one keeps opening the copies made with it)."""
        try:
            key = offsite.rotate_key()
        except EnvError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "mas-backup-key", True, detail="recovery key replaced")
        return {"key": key, **offsite.settings()}

    @app.post("/api/self-backup/remote/test")
    async def offsite_test(_: SessionInfo = Depends(current_session)) -> dict:
        try:
            return {"ok": True, **await asyncio.to_thread(offsite.test)}
        except (OffsiteError, EnvError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/host-alerts")
    def host_alerts_get(_: SessionInfo = Depends(current_session)) -> dict:
        return host_alerts.settings()

    @app.put("/api/host-alerts")
    def host_alerts_put(body: dict, s: SessionInfo = Depends(current_session)) -> dict:
        try:
            result = host_alerts.configure(body)
        except NotifyError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "host-alerts-config", True, detail="on" if result["enabled"] else "off")
        return result

    dep_updater = DepUpdater(db, host, config, github_client, deployer, dep_audit, notifier, runner=dep_runner)

    def dependencies_payload() -> dict:
        apps = []
        for row in dep_audit.report():
            up = dep_updater.state(row["app"])
            row["update"] = {k: up.get(k) for k in ("state", "at", "sha", "error", "done", "failed", "manual", "pr", "release_id")} if up else None
            apps.append(row)
        return {"settings": {**dep_audit.settings(), "auto": dep_updater.mode()}, "apps": apps}

    @app.get("/api/dependencies")
    def dependencies_get(_: SessionInfo = Depends(current_session)) -> dict:
        return dependencies_payload()

    @app.post("/api/dependencies/update")
    async def dependencies_update(app_id: str, s: SessionInfo = Depends(current_session)) -> dict:
        found = db.get_app(app_id)
        if found is None:
            raise HTTPException(404, f"unknown app {app_id}")
        try:
            rec = await asyncio.to_thread(dep_updater.update, found, None, "manual")
        except DepUpdateError as exc:
            raise HTTPException(409, str(exc)) from None
        db.audit(s.username, "deps-update-start", rec.get("state") != "failed", service_id=app_id, detail=rec.get("state"))
        return dependencies_payload()

    dep_running = asyncio.Lock()

    @app.post("/api/dependencies/scan")
    async def dependencies_scan(app_id: str | None = None, s: SessionInfo = Depends(current_session)) -> dict:
        apps = None
        if app_id:
            found = db.get_app(app_id)
            if found is None:
                raise HTTPException(404, f"unknown app {app_id}")
            apps = [found]
        if dep_running.locked():
            raise HTTPException(409, "a check is already running")
        async with dep_running:
            await asyncio.to_thread(dep_audit.run, apps, "manual")
        db.audit(s.username, "deps-scan", True, detail=app_id or "all")
        return dependencies_payload()

    @app.put("/api/dependencies/settings")
    def dependencies_settings(body: dict, s: SessionInfo = Depends(current_session)) -> dict:
        if "enabled" in body and not isinstance(body["enabled"], bool):
            raise HTTPException(400, "enabled: true or false")
        if "auto" in body and body["auto"] not in ("off", "pr", "push"):
            raise HTTPException(400, "auto: off, pr or push")
        if "enabled" in body:
            dep_audit.configure(body["enabled"])
        if "auto" in body:
            dep_updater.configure(body["auto"])
        result = {**dep_audit.settings(), "auto": dep_updater.mode()}
        db.audit(s.username, "deps-config", True, detail=f"check {'on' if result['enabled'] else 'off'}, upgrades {result['auto']}")
        return result

    @app.post("/api/host-alerts/test")
    async def host_alerts_test(_: SessionInfo = Depends(current_session)) -> dict:
        return {"sent": await asyncio.to_thread(host_alerts.test)}

    @app.post("/api/account/totp/setup")
    def totp_setup(body: PasswordOnly, s: SessionInfo = Depends(any_session)) -> dict:
        user = require_password(s, body.password)
        # Replacing the authenticator needs the current one: password + session are not enough.
        if user["totp_secret"] and not require_code(s, user, body.code):
            raise HTTPException(403, "enter the current code of your authenticator app")
        secret = auth.new_totp_secret()
        db.update_user(user["id"], totp_pending=secret)
        uri = auth.provisioning_uri(secret, s.username)
        return {"secret": secret, "uri": uri, "qr_svg": auth.qr_svg(uri)}

    @app.post("/api/account/totp/enable")
    def totp_enable(body: CodeBody, s: SessionInfo = Depends(any_session)) -> dict:
        user = db.get_user_by_id(s.user_id)
        pending = user["totp_pending"]
        if not pending:
            raise HTTPException(400, "start the setup first")
        step = auth.match_totp(pending, body.code)
        if step is None:
            raise HTTPException(400, "wrong code, check your phone's clock")
        db.update_user(user["id"], totp_secret=pending, totp_pending=None, totp_last_step=step)
        db.delete_user_sessions(user["id"], keep=s.token_hash)
        db.audit(s.username, "2fa-enable", True)
        return {"ok": True, "recovery_codes": auth.store_recovery_codes(db, user["id"])}

    @app.get("/api/account/passkeys")
    def list_passkeys(s: SessionInfo = Depends(any_session)) -> list[dict]:
        return [{k: p[k] for k in ("id", "name", "created_at", "last_used", "rp_id")} for p in db.list_passkeys(s.user_id)]

    @app.post("/api/account/passkeys/options")
    def passkey_register_options(body: PasswordOnly, request: Request, s: SessionInfo = Depends(any_session)) -> dict:
        """A passkey signs in on its own: adding one costs the password, and the code when 2FA is on, so a stolen
        session cannot leave a way back in behind it."""
        user = require_password(s, body.password)
        if user["totp_secret"] and not require_code(s, user, body.code):
            raise HTTPException(403, "wrong two-factor code")
        if len(db.list_passkeys(s.user_id)) >= 20:
            raise HTTPException(400, "20 passkeys at most: remove one you no longer use")
        rp_id, origin = passkey_site(request)
        challenge = passkey_register_challenges.new("register", s.user_id, rp_id, origin)
        return {"challenge": challenge, "rp": {"id": rp_id, "name": "Mas"},
                "user": {"id": webauthn.user_handle(s.user_id), "name": s.username, "displayName": s.username},
                "pubKeyCredParams": [{"type": "public-key", "alg": a} for a in webauthn.ALGORITHMS],
                "timeout": webauthn.CHALLENGE_TTL * 1000, "attestation": "none",
                "authenticatorSelection": {"residentKey": "required", "requireResidentKey": True,
                                           "userVerification": "required"},
                "excludeCredentials": [{"type": "public-key", "id": p["credential_id"]}
                                       for p in db.list_passkeys(s.user_id)]}

    @app.post("/api/account/passkeys")
    def passkey_register(body: PasskeyFinish, s: SessionInfo = Depends(any_session)) -> dict:
        try:
            pending = passkey_register_challenges.take(body.challenge, "register")
            if pending.user_id != s.user_id:
                raise webauthn.WebAuthnError("this request was made for another account")
            cred = webauthn.verify_registration(body.response, pending, body.challenge)
        except webauthn.WebAuthnError as exc:
            raise HTTPException(400, str(exc)) from None
        if db.get_passkey(cred.credential_id):
            raise HTTPException(409, "this passkey is already added")
        name = " ".join(body.name.split())[:60] or "Passkey"
        passkey_id = db.add_passkey(s.user_id, cred.credential_id, cred.public_key, cred.sign_count, pending.rp_id, name)
        db.audit(s.username, "passkey-add", True, detail=name)
        return {"id": passkey_id, "name": name}

    @app.post("/api/account/passkeys/{passkey_id}/delete")
    def passkey_delete(passkey_id: int, body: PasswordOnly, s: SessionInfo = Depends(any_session)) -> dict:
        require_password(s, body.password)
        if not db.delete_passkey(s.user_id, passkey_id):
            raise HTTPException(404, "no such passkey")
        db.audit(s.username, "passkey-remove", True, detail=f"#{passkey_id}")
        return {"ok": True}

    @app.get("/api/account/recovery")
    def recovery_count(s: SessionInfo = Depends(any_session)) -> dict:
        return {"remaining": db.count_recovery_codes(s.user_id)}

    @app.post("/api/account/recovery")
    def recovery_regenerate(body: DisableTotpBody, s: SessionInfo = Depends(any_session)) -> dict:
        """New set of recovery codes (the old ones stop working). Needs the password and a current code."""
        user = require_password(s, body.password)
        if not user["totp_secret"] or not require_code(s, user, body.code):
            raise HTTPException(403, "wrong code")
        db.audit(s.username, "recovery-codes", True)
        return {"recovery_codes": auth.store_recovery_codes(db, user["id"])}

    @app.post("/api/account/totp/disable")
    def totp_disable(body: DisableTotpBody, s: SessionInfo = Depends(any_session)) -> dict:
        user = require_password(s, body.password)
        if not user["totp_secret"] or not require_code(s, user, body.code):
            raise HTTPException(403, "wrong code")
        db.update_user(user["id"], totp_secret=None, totp_pending=None, totp_last_step=0)
        db.delete_user_sessions(user["id"], keep=s.token_hash)  # what relied on the second factor goes too
        revoked = db.delete_user_api_tokens(user["id"])
        db.audit(s.username, "2fa-disable", True, detail=f"{revoked} API token(s) revoked" if revoked else None)
        return {"ok": True}

    # -- API tokens and the MCP endpoint (Settings → Claude) ------------------

    @app.get("/api/tokens")
    def list_tokens(_: SessionInfo = Depends(current_session)) -> list[dict]:
        def decode(v: str | None) -> list | None:
            try:
                return json.loads(v) if v else None
            except ValueError:
                return []
        return [{**t, "apps": decode(t.get("apps")), "ips": decode(t.get("ips"))} for t in db.list_api_tokens()]

    @app.post("/api/tokens")
    def create_token(body: TokenBody, s: SessionInfo = Depends(current_session)) -> dict:
        """A token lasts beyond the session: it costs the password, and the 2FA code when enabled,
        so a stolen session cannot mint a lasting one."""
        user = require_password(s, body.password)
        if user["totp_secret"] and not require_code(s, user, body.code):
            raise HTTPException(403, "wrong two-factor code")
        name = body.name.strip()[:60] or "token"
        token = auth.new_api_token()
        scope = body.scope or ("write" if body.write else "read")
        expires = time.time() + body.days * 86400 if body.days else None
        apps = sorted(set(body.apps or []))
        unknown = [a for a in apps if db.get_app(a) is None]
        if unknown:
            raise HTTPException(400, f"unknown apps: {', '.join(unknown[:5])}")
        if apps and scope == "create":
            raise HTTPException(400, "a token limited to some apps cannot create new ones")
        try:
            ips = auth.token_networks(body.ips or [])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        token_id = db.create_api_token(name, auth.hash_token(token), user["id"], scope, expires, apps or None,
                                       ips or None)
        db.audit(s.username, "api-token-create", True,
                 detail=f"{name} ({scope}{'; apps: ' + ', '.join(apps) if apps else ''}"
                        f"{'; from: ' + ', '.join(ips) if ips else ''})")
        return {"id": token_id, "name": name, "scope": scope, "expires_at": expires, "apps": apps or None,
                "ips": ips or None, "token": token}

    @app.delete("/api/tokens/{token_id}")
    def revoke_token(token_id: int, s: SessionInfo = Depends(current_session)) -> dict:
        if not db.delete_api_token(token_id):
            raise HTTPException(404, "unknown token")
        db.audit(s.username, "api-token-revoke", True, detail=str(token_id))
        return {"ok": True}

    def mcp_payload() -> dict:
        return {"enabled": db.get_setting(mcp_endpoint.SETTING) == "1", "path": "/mcp",
                "allowed_repos": agent_apps.allowed_repos(db)}

    @app.get("/api/mcp")
    def mcp_status(_: SessionInfo = Depends(current_session)) -> dict:
        return mcp_payload()

    @app.put("/api/mcp")
    def mcp_settings(body: McpBody, s: SessionInfo = Depends(current_session)) -> dict:
        if body.enabled is not None:
            db.set_setting(mcp_endpoint.SETTING, "1" if body.enabled else None)
            db.audit(s.username, "mcp-enable" if body.enabled else "mcp-disable", True)
        if body.allowed_repos is not None:
            try:
                repos = agent_apps.set_allowed_repos(db, body.allowed_repos)
            except agent_apps.AgentError as exc:
                raise HTTPException(400, str(exc)) from None
            db.audit(s.username, "mcp-allowed-repos", True, detail=", ".join(repos) or "(none)")
        return mcp_payload()

    app.state.deployer = deployer
    hook_guard = WebhookGuard()  # one for GitHub and GitLab: a single cap on the bodies read at once
    api_deploy.register(app, host=host, config=config, db=db, scanner=scanner, current_session=current_session,
                        deployer=deployer, github_client=github_client, reset_github=github_cache.clear,
                        appdb=appdb, projects=projects, client_ip=client_ip, kept_backups=kept_backups,
                        hook_guard=hook_guard)
    api_projects.register(app, host=host, config=config, db=db, scanner=scanner, current_session=current_session,
                          deployer=deployer, projects=projects)
    app.state.projects = projects
    api_dns.register(app, host=host, config=config, db=db, current_session=current_session, deployer=deployer,
                     stacks=stacks, opener=ovh_opener)
    agent_apps.register(app, host=host, config=config, db=db, current_session=current_session, deployer=deployer,
                        github_client=github_client, opener=ovh_opener)
    api_supabase.register(app, host=host, db=db, current_session=current_session, deployer=deployer,
                          manager=supabase, appdb=appdb, client_ip=client_ip)
    app.state.appdb = appdb
    api_stacks.register(app, db=db, current_session=current_session, manager=stacks, backups=stack_backups)
    api_cluster.register(app, db=db, current_session=current_session, cluster=cluster, deployer=deployer)
    app.state.cluster = cluster
    api_builds.register_host(app, here=build_host, peer=app.state.peer)
    api_builds.register(app, db=db, current_session=current_session, builds=builds)
    app.state.builds = builds
    resources.works_alone = lambda target: app.state.helpers.always_on(target["id"])
    resources.declared_memory = lambda target: app.state.helpers.declared_memory(target["id"])
    whole_update = ClusterUpdate(cluster, updater)
    app.state.whole_update = whole_update
    app.state.lan_port = None  # set by `mas serve`: tests and the CLI open no port
    cluster.announce = host_alerts.event
    api_jobs.register(app, db=db, current_session=current_session, jobs=jobs)
    app.state.jobs = jobs
    api_resources.register(app, db=db, current_session=current_session, deployer=deployer, resources=resources,
                           containers=lambda: list(usage._containers().values()))
    api_advisor.register(app, db=db, current_session=current_session, advisor=advisor, pool=pool, robot=robot,
                         require_password=require_password, claude_login=claude_login, autopilot=autopilot)
    api_maintenance.register(app, db=db, current_session=current_session, maintenance=maintenance, client_ip=client_ip)
    # GitLab: a second code host (deploys, merge request previews) and the mirror of GitHub repositories into it
    gitlab_ref: list = [lambda: None]
    mirror = gitlab_mod.Mirror(host, db, Path(db.path).parent, github_client, lambda: gitlab_ref[0]())
    gitlab_backup = gitlab_mod.OmnibusBackup(host, db, Path(db.path).parent, offsite)
    gitlab_ref[0] = api_gitlab.register(app, host=host, config=config, db=db, current_session=current_session,
                                        require_password=require_password, deployer=deployer, scanner=scanner,
                                        cluster=cluster, mirror=mirror, backup=gitlab_backup,
                                        client_ip=client_ip, hook_guard=hook_guard)
    app.state.gitlab_backup = gitlab_backup
    deployer.gitlab = robot.gitlab = gitlab_ref[0]
    app.state.mirror = mirror
    app.state.supabase_manager = supabase

    @app.get("/api/front")
    def front_status(_=Depends(current_session)) -> dict:
        """Which web server holds ports 80/443: nginx (default), or Caddy / Apache in front of it."""
        from mas.front import blocking_sites
        cfg = deployer.front.get()
        return {"front": cfg, "available": {"caddy": host.exists("/etc/caddy/Caddyfile"),
                                            "apache": bool(deployer.front._apache_dir())},
                "blocking": [] if cfg else blocking_sites(host)}
    app.state.resources = resources
    app.state.stacks = stacks
    app.state.stack_backups = stack_backups
    kept_backups.offsite = offsite  # the apps' uploads and SQLite databases too
    app.state.kept_backups = kept_backups
    stack_backups.offsite = offsite  # services (a GitLab of the catalog too) leave the server every night
    api_cms.register(app, db=db, any_session=any_session, current_session=current_session, manager=cms,
                     stats=site_stats, geo=geo, compliance=compliance, notifier=notifier, uptime=uptime,
                     rules=site_rules, engine=seo_engine)
    api_seo.register(app, db=db, engine=seo_engine, any_session=any_session, current_session=current_session)

    api_shares.register(app, db=db, current_session=current_session, client_ip=client_ip)

    # -- dashboard ---------------------------------------------------------

    # -- updating Mas from the dashboard -----------------------------------

    @app.get("/api/audit-syslog")
    def audit_syslog_get(_=Depends(current_session)) -> dict:
        return {"enabled": auditsyslog.enabled(db, config), "locked": bool(config.audit_syslog)}

    @app.put("/api/audit-syslog")
    def audit_syslog_put(body: dict, s=Depends(current_session)) -> dict:
        on = bool(body.get("enabled"))
        if not on and config.audit_syslog:
            raise HTTPException(409, "turned on in /etc/mas/config.toml (audit_syslog = true): only there can it go off")
        if on:
            db.set_setting(auditsyslog.SETTING, "1")
            db.audit(s.username, "audit-syslog", True, detail="on")
        else:  # said in the system log before it stops: whoever reads it there knows why the lines stop
            db.audit(s.username, "audit-syslog", True, detail="off")
            db.set_setting(auditsyslog.SETTING, None)
        return audit_syslog_get(s)

    @app.get("/api/update")
    def update_status(force: bool = Query(False), _=Depends(current_session)) -> dict:
        """Is the official repository ahead of this server? Looked at most once an hour (a button forces a look)."""
        return whole_update.status(updater.status(force))

    @app.post("/api/update")
    def update_start(s=Depends(current_session)) -> dict:
        """Run ``mas self-update`` in its own systemd unit: this service restarts during it. With other servers, they
        are updated first, one at a time (mas.clusterupdate)."""
        before = updater.status()
        try:
            result = whole_update.start(s.username)
        except UpdateError as exc:
            db.audit(s.username, "mas-update", False, detail=str(exc)[:500])
            raise HTTPException(409 if "already" in str(exc) else 500, str(exc)) from None
        db.audit(s.username, "mas-update", True, detail=f"from {before['version']} ({before['sha']}), {before['behind']} commit(s) behind")
        return result

    @app.get("/api/update/progress")
    def update_progress(_=Depends(current_session)) -> dict:
        return whole_update.progress()

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PATCH", "PUT", "DELETE"])
    def api_not_found(path: str) -> JSONResponse:
        return JSONResponse({"detail": "not found"}, status_code=404)

    from starlette.routing import Route
    app.router.routes.append(Route("/mcp", mcp, methods=["GET", "POST", "DELETE"]))

    # goals per visitor address; a full table makes room (a flood of addresses must not turn goals off for every site)
    goal_limiter = auth.RateLimiter(max_hits=120, window_seconds=60, evict=True)
    # then per /24 or /48: rotating IPv6 addresses must not turn into an endless stream of database writes
    goal_net_limiter = auth.RateLimiter(max_hits=1200, window_seconds=60, evict=True)
    # a flood of new addresses pushes the oldest out instead of closing every preview link for everyone
    preview_limiter = auth.RateLimiter(max_hits=120, window_seconds=600, evict=True)  # previews read GitHub: its hourly quota is shared
    # cookie choices per address and day, then per /24 or /48: a flood of addresses pushes the oldest out instead of
    # turning the proof log off for every visitor of every site
    consent_limiter = auth.RateLimiter(max_hits=30, window_seconds=86400, evict=True)
    consent_net_limiter = auth.RateLimiter(max_hits=1000, window_seconds=86400, evict=True)
    # proofs kept per site and /24 or /48 a day: one sender's block cannot fill a site's daily share of the log
    # (cookies.LOG_PER_DAY) and leave the real visitors' choices unproven; past it, the choice is still counted
    proof_limiter = auth.RateLimiter(max_hits=200, window_seconds=86400, evict=True)

    @app.get("/t.js", include_in_schema=False)
    def tracker_script() -> Response:
        """The one-line snippet sites add to count conversions (see mas.goals)."""
        return Response(goals_mod.SCRIPT, media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=3600"})

    @app.post("/t/e", include_in_schema=False)
    async def tracker_event(request: Request) -> Response:
        """A goal reached on a site. Public and cross-origin on purpose: always answers 204."""
        try:
            body = await request.body()
            ip = client_ip(request)
            net = auth.network_key(ip)
            if len(body) <= goals_mod.MAX_BODY and not goal_limiter.blocked(ip) and not goal_net_limiter.blocked(net):
                goal_limiter.hit(ip)
                goal_net_limiter.hit(net)
                goal = str(json.loads(body).get("g", ""))
                await asyncio.to_thread(goals_mod.record, db, request.headers.get("origin", ""), ip,
                                        request.headers.get("user-agent", ""), goal)
        except (ValueError, AttributeError):
            pass
        return Response(status_code=204)

    @app.get("/status/{app_id}", include_in_schema=False)
    def status_page(app_id: str) -> Response:
        """Public status page of a site, only when its owner switched it on."""
        target = db.get_app(app_id)
        if target is None or db.get_setting(f"status_page:{app_id}") != "1":
            return Response("not found", status_code=404, media_type="text/plain")
        return Response(uptime.status_html(target), media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "public, max-age=30", "X-Robots-Tag": "noindex"})

    PREVIEW_HEADERS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer",
                       "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
                       "X-Content-Type-Options": "nosniff"}

    def preview_allowed(request: Request) -> bool:
        ip = client_ip(request)
        if preview_limiter.blocked(ip):
            return False
        preview_limiter.hit(ip)
        return True

    @app.get("/preview/{token}", include_in_schema=False)
    def preview_page(token: str, request: Request) -> Response:
        """A private preview of one CMS entry (see mas.preview): signed link, no account."""
        if not preview_allowed(request):
            return Response("Too many requests, try again in a few minutes.", status_code=429, media_type="text/plain",
                            headers=PREVIEW_HEADERS)
        ref = preview_mod.check(db, token)
        target = db.get_app(ref["app_id"]) if ref else None
        if ref is None or target is None:
            return Response("This preview link is not valid anymore.", status_code=404, media_type="text/plain",
                            headers=PREVIEW_HEADERS)
        try:
            schema, _ = cms.schema(ref["app_id"])
            collection = next(c for c in schema["collections"] if c["id"] == ref["cid"])
            entry = cms.load_entry(ref["app_id"], ref["cid"], ref["slug"])
        except (CmsError, StopIteration):
            return Response("This entry does not exist anymore.", status_code=404, media_type="text/plain",
                            headers=PREVIEW_HEADERS)
        return Response(preview_mod.page(target["name"], collection, entry, token, ref["expires"]),
                        media_type="text/html; charset=utf-8", headers=PREVIEW_HEADERS)

    @app.get("/preview/{token}/image", include_in_schema=False)
    def preview_image(token: str, request: Request, src: str = Query(max_length=500)) -> Response:
        if not preview_allowed(request):
            return Response("too many requests", status_code=429, media_type="text/plain", headers=PREVIEW_HEADERS)
        ref = preview_mod.check(db, token)
        if ref is None:
            return Response("not found", status_code=404, media_type="text/plain", headers=PREVIEW_HEADERS)
        try:
            data, mime = cms.read_image(ref["app_id"], src)
        except CmsError:
            return Response("not found", status_code=404, media_type="text/plain", headers=PREVIEW_HEADERS)
        return Response(data, media_type=mime, headers=PREVIEW_HEADERS)

    @app.get("/cookies.js", include_in_schema=False)
    def cookies_script() -> Response:
        """The cookie consent banner a site embeds (see mas.cookies)."""
        return Response(cookies_mod.SCRIPT, media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=600"})

    @app.get("/t/c", include_in_schema=False)
    def cookies_config(h: str = Query("", max_length=253)) -> JSONResponse:
        """Banner settings of the site served at host ``h``; read by the script from another origin."""
        data = cookies_mod.public_config(db, h.strip().lower()) if h else {"enabled": False}
        return JSONResponse(data, headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=60"})

    @app.post("/t/k", include_in_schema=False)
    async def cookies_decision(request: Request) -> Response:
        """A visitor's choice on the banner, counted per day (accept, reject, custom). Always 204."""
        try:
            body = await request.body()
            ip = client_ip(request)
            net = auth.network_key(ip)
            if len(body) <= goals_mod.MAX_BODY and not consent_limiter.blocked(ip) and not consent_net_limiter.blocked(net):
                consent_limiter.hit(ip)  # a visitor chooses once or twice: past 30 a day, a script
                consent_net_limiter.hit(net)  # many /64s of one provider block are one sender
                host = urlparse(request.headers.get("origin", "")).hostname or ""
                sent = json.loads(body)
                consent_id = str(sent.get("i") or "")
                proof_key = f"{host.lower()}|{net}"
                if proof_limiter.blocked(proof_key):
                    consent_id = ""  # counted, not kept as a proof
                elif consent_id:
                    proof_limiter.hit(proof_key)
                await asyncio.to_thread(cookies_mod.record, db, host.lower(), str(sent.get("d", "")), None,
                                        consent_id, sent.get("c") if isinstance(sent.get("c"), dict) else None,
                                        str(sent.get("v") or ""))
        except (ValueError, AttributeError):
            pass
        return Response(status_code=204)

    static_dir = web_dir or default_web_dir(config)
    if static_dir is not None:
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="web")
    else:
        @app.get("/")
        def no_dashboard() -> JSONResponse:
            return JSONResponse({"detail": "dashboard not built (cd web && npm ci && npm run build)"},
                                status_code=503)

    # Outermost: refuses large bodies before any route or middleware reads them (see mas.bodylimit).
    app.add_middleware(BodyLimit, limit=BODY_LIMIT, exempt=STREAMED_ROUTES)
    return app
