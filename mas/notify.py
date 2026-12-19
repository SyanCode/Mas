"""Notifications: e-mail and webhooks (Slack, Discord, anything that takes JSON) about a site.

Events: ``compliance`` (the audit found new blocking issues or the score fell), ``deploy_failed``,
``scheduled`` (a scheduled entry went live), ``uptime`` (the site went down or came back) and a weekly
``digest`` for the client. The mail server and webhook addresses are kept encrypted; only
administrators set them.
"""

from __future__ import annotations

import functools
import http.client
import ipaddress
import json
import logging
import smtplib
import socket
import ssl
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from urllib.parse import urlsplit

from mas.config import Config
from mas.db import Database
from mas.envcrypt import EnvError, load_fernet
from mas.host import Host
from mas import mailhtml

log = logging.getLogger(__name__)

EVENTS = ("compliance", "deploy_failed", "scheduled", "uptime", "digest", "updates")
SECURITY = ("none", "starttls", "ssl")
DEFAULT_SITE = {"emails": [], "webhook": "", "events": ["compliance", "deploy_failed", "uptime", "updates"], "digest": False}
EMAIL_RE = __import__("re").compile(r"^[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+$")


class NotifyError(Exception):
    pass


def _resolve(hostname: str) -> list[str]:
    try:
        return [info[4][0] for info in socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)]
    except (OSError, UnicodeError):
        return []


def internal_address(hostname: str, resolver=_resolve) -> str | None:
    """The private, loopback or link-local address a name points to (a webhook must not reach this server's
    network or the cloud metadata service), or None when every address is public."""
    try:
        candidates = [ipaddress.ip_address(hostname.strip("[]"))]
    except ValueError:
        candidates = []
        for raw in resolver(hostname):
            try:
                candidates.append(ipaddress.ip_address(raw.split("%", 1)[0]))
            except ValueError:
                continue
    for ip in candidates:
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.version == 6 and (ip in NAT64 or int(ip) >> 32 == 0):
            # NAT64 (64:ff9b::/96) and IPv4-compatible (::a.b.c.d) addresses reach the IPv4 address they embed
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip.version == 6 and ip in LOCAL_NAT64:
            return str(ip)  # a local NAT64 gateway (RFC 8215) reaches any IPv4 address, internal ones included
        elif ip.version == 6 and ip.sixtofour is not None:
            ip = ip.sixtofour  # 6to4 (2002::/16) embeds an IPv4 address; Python 3.11 calls the whole range global
        if not ip.is_global or ip.is_multicast:
            return str(ip)
    return None


NAT64 = ipaddress.ip_network("64:ff9b::/96")
LOCAL_NAT64 = ipaddress.ip_network("64:ff9b:1::/48")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001 - urllib's signature
        raise urllib.error.HTTPError(newurl, code, "webhook redirects are not followed", headers, fp)


def _check_peer(conn) -> None:
    """After the connection is made: the address really reached must be public. The name was checked before, but
    a second DNS answer (rebinding, a TTL of 0) could point it at 127.0.0.1 or the metadata service in between."""
    if conn.host in conn.mas_allow or urllib.request.getproxies():  # through a proxy, the proxy resolves the name
        return
    try:
        peer = conn.sock.getpeername()[0]
    except (OSError, AttributeError, IndexError):
        return
    if (inside := internal_address(peer)) is not None:
        conn.sock.close()
        conn.sock = None
        raise OSError(f"{conn.host} resolved to the private address {inside}")


class _GuardedHTTP(http.client.HTTPConnection):
    def __init__(self, *args, mas_allow=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.mas_allow = mas_allow

    def connect(self):
        super().connect()
        _check_peer(self)


class _GuardedHTTPS(http.client.HTTPSConnection):
    def __init__(self, *args, mas_allow=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.mas_allow = mas_allow

    def connect(self):
        super().connect()
        _check_peer(self)


class _GuardedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, allow=()):
        super().__init__()
        self.allow = tuple(allow)

    def http_open(self, req):
        return self.do_open(functools.partial(_GuardedHTTP, mas_allow=self.allow), req)


class _GuardedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, allow=()):
        super().__init__()
        self.allow = tuple(allow)

    def https_open(self, req):
        return self.do_open(functools.partial(_GuardedHTTPS, mas_allow=self.allow), req, context=self._context)


def public_opener(*handlers, allow_hosts=()) -> urllib.request.OpenerDirector:
    """An opener whose connections only ever reach public addresses (except the names in ``allow_hosts``)."""
    return urllib.request.build_opener(*handlers, _GuardedHTTPHandler(allow_hosts), _GuardedHTTPSHandler(allow_hosts))


_webhook_opener = public_opener(_NoRedirect)


def _log_tail(path: str | None, lines: int = 25, limit: int = 4000) -> str:
    """The last lines of a build log (empty when there is none)."""
    if not path:
        return ""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - limit))
            return "\n".join(fh.read().decode("utf-8", "replace").splitlines()[-lines:])
    except OSError:
        return ""


class Notifier:
    def __init__(self, db: Database, host: Host, config: Config, stats=None, compliance=None) -> None:
        self.db, self.host, self.config = db, host, config
        self.stats, self.compliance = stats, compliance  # for the weekly digest
        self.opener = _webhook_opener.open  # replaced in tests; never follows a redirect
        self.resolver = _resolve  # replaced in tests
        self.smtp_factory = None  # replaced in tests: (host, port, security) -> connection

    # -- secrets ------------------------------------------------------------------------------------

    def _fernet(self):
        return load_fernet(self.host, self.config.secret_key_path)

    def _seal(self, text: str) -> str:
        return self._fernet().encrypt(text.encode()).decode() if text else ""

    def _open(self, token: str) -> str:
        try:
            return self._fernet().decrypt(token.encode()).decode() if token else ""
        except Exception as exc:  # noqa: BLE001
            raise EnvError("cannot decrypt (secret key changed?)") from exc

    # -- settings -----------------------------------------------------------------------------------

    def smtp(self, reveal: bool = False) -> dict:
        raw = json.loads(self.db.get_setting("smtp") or "{}")
        out = {"host": raw.get("host", ""), "port": raw.get("port", 587), "security": raw.get("security", "starttls"),
               "user": raw.get("user", ""), "from": raw.get("from", ""), "has_password": bool(raw.get("password"))}
        if reveal:
            out["password"] = self._open(raw.get("password", ""))
        return out

    def set_smtp(self, body: dict) -> dict:
        old = json.loads(self.db.get_setting("smtp") or "{}")
        host, port = str(body.get("host", "")).strip(), body.get("port", 587)
        sender, security = str(body.get("from", "")).strip(), body.get("security", "starttls")
        if host and (not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535):
            raise NotifyError("port: 1 to 65535")
        if security not in SECURITY:
            raise NotifyError("security: none, starttls or ssl")
        if host and not EMAIL_RE.fullmatch(sender):
            raise NotifyError("sender: an e-mail address")
        password = old.get("password", "")
        user = str(body.get("user", "")).strip()
        given = {"host": host, "port": port, "security": security, "user": user}
        defaults = {"host": "", "port": 587, "security": "starttls", "user": ""}
        if any(key in body and given[key] != old.get(key, defaults[key]) for key in given):
            password = ""  # the saved password only ever goes to the server it was typed for
        if body.get("password"):
            password = self._seal(str(body["password"]))
        if body.get("clear_password"):
            password = ""
        self.db.set_setting("smtp", json.dumps({"host": host, "port": port, "security": security,
                                                "user": user, "from": sender,
                                                "password": password}))
        return self.smtp()

    def site(self, app_id: str, reveal: bool = False) -> dict:
        raw = json.loads(self.db.get_setting(f"notify:{app_id}") or "null") or {}
        out = {**DEFAULT_SITE, **{k: raw[k] for k in DEFAULT_SITE if k in raw}}
        webhook = self._open(raw.get("webhook_sealed", "")) if raw.get("webhook_sealed") else ""
        out["webhook"] = webhook if reveal else ""
        out["has_webhook"] = bool(webhook)
        return out

    def set_site(self, app_id: str, body: dict) -> dict:
        emails = body.get("emails", [])
        if not isinstance(emails, list) or len(emails) > 10 or any(not isinstance(e, str) or not EMAIL_RE.fullmatch(e.strip()) for e in emails):
            raise NotifyError("emails: up to 10 valid addresses")
        events = body.get("events", [])
        if not isinstance(events, list) or any(e not in EVENTS for e in events):
            raise NotifyError(f"events: {', '.join(EVENTS)}")
        raw = json.loads(self.db.get_setting(f"notify:{app_id}") or "null") or {}
        sealed = raw.get("webhook_sealed", "")
        webhook = str(body.get("webhook", "")).strip()
        if webhook:
            parts = urlsplit(webhook)
            if parts.scheme != "https" or not parts.hostname:
                raise NotifyError("webhook: an https:// address")
            if inside := internal_address(parts.hostname, self.resolver):
                raise NotifyError(f"webhook: {parts.hostname} points to {inside}, a private address")
            sealed = self._seal(webhook)
        elif body.get("clear_webhook"):
            sealed = ""
        self.db.set_setting(f"notify:{app_id}", json.dumps({
            "emails": [e.strip() for e in emails], "webhook_sealed": sealed, "events": [e for e in EVENTS if e in events],
            "digest": bool(body.get("digest"))}))
        return self.site(app_id)

    # -- sending ------------------------------------------------------------------------------------

    def send_email(self, to: list[str], subject: str, text: str, html: str | None = None) -> None:
        cfg = self.smtp(reveal=True)
        if not cfg["host"] or not to:
            raise NotifyError("the mail server is not set up")
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = cfg["from"], ", ".join(to), subject
        msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid()
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")
        if self.smtp_factory:
            conn = self.smtp_factory(cfg["host"], cfg["port"], cfg["security"])
        elif cfg["security"] == "ssl":
            conn = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=20, context=ssl.create_default_context())
        else:
            conn = smtplib.SMTP(cfg["host"], cfg["port"], timeout=20)
        try:
            if cfg["security"] == "starttls" and not self.smtp_factory:
                conn.starttls(context=ssl.create_default_context())
            if cfg["user"]:
                conn.login(cfg["user"], cfg["password"])
            conn.send_message(msg)
        except (smtplib.SMTPException, OSError) as exc:
            raise NotifyError(f"e-mail: {exc}") from None
        finally:
            try:
                conn.quit()
            except Exception:  # noqa: BLE001
                pass

    def send_webhook(self, url: str, title: str, text: str, event: str, site: str) -> None:
        body = json.dumps({"text": f"*{title}*\n{text}", "content": f"**{title}**\n{text}", "title": title,
                           "message": text, "event": event, "site": site}).encode()
        hostname = urlsplit(url).hostname or ""
        if inside := internal_address(hostname, self.resolver):  # checked again: the name may have changed
            raise NotifyError(f"webhook: {hostname} points to {inside}, a private address")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": "mas"})
        try:
            with self.opener(req, timeout=15) as resp:  # noqa: S310 - https only, set by an administrator
                if resp.status >= 400:
                    raise NotifyError(f"webhook answered {resp.status}")
        except OSError as exc:
            raise NotifyError(f"webhook: {exc}") from None

    def notify(self, app_id: str, event: str, title: str, text: str, *, level: str | None = None,
               facts: list[tuple[str, str]] | None = None, pre: str = "", pre_title: str = "") -> list[str]:
        """Tell the people and tools set for this site; returns what was reached. Never raises.
        The e-mail is also sent as HTML (``facts``: extra rows, ``pre``: a block of log lines)."""
        cfg = self.site(app_id, reveal=True)
        if event not in cfg["events"] and not (event == "digest" and cfg["digest"]):
            return []
        app = self.db.get_app(app_id) or {"name": app_id}
        reached = []
        if cfg["webhook"]:
            try:
                self.send_webhook(cfg["webhook"], f"{app['name']}: {title}", text, event, app_id)
                reached.append("webhook")
            except (NotifyError, EnvError) as exc:
                log.warning("webhook for %s failed: %s", app_id, exc)
        if cfg["emails"]:
            try:
                domain = app.get("domain") or ""
                tiles = [(k, v) for k, v in (facts or []) if len(v) <= 16][:3]  # short values become the big numbers
                rows = [("Site", app["name"] + (f" ({domain})" if domain else "")), *[f for f in (facts or []) if f not in tiles],
                        ("When", datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"))]
                html = mailhtml.render(
                    title=title, level=level or ("info" if event in ("digest", "scheduled") else "alert"), text=text, facts=rows, tiles=tiles, context=domain or app["name"],
                    pre=pre, pre_title=pre_title, button=("Open the site", f"https://{domain}/") if domain else None,
                    footer="You get this message because you are listed for this site in Mas (Notifications). Change it there at any time.")
                self.send_email(cfg["emails"], f"[{app['name']}] {title}", text, html)
                reached.append("email")
            except (NotifyError, EnvError) as exc:
                log.warning("e-mail for %s failed: %s", app_id, exc)
        self.db.audit("notifier", "cms-notify", bool(reached) or not (cfg["webhook"] or cfg["emails"]), service_id=app_id,
                      detail=f"{event}: {', '.join(reached) or 'nobody reached'}")
        return reached

    # -- what the background loop checks ---------------------------------------------------------------

    def digest_text(self, app: dict, today: date | None = None) -> str:
        today = today or date.today()
        lines = [f"Weekly report for {app['name']} ({app.get('domain') or 'no domain'})", ""]
        report = self.stats.report(app, 7, today) if self.stats and app.get("domain") else None
        if report and report["totals"]:
            t = report["totals"]
            lines += [f"Visits (7 days): {t['pageviews']} page views, {t['visitors']} visitors",
                      f"Conversion rate: {report['conversion']['rate']}%"]
            if report["top_pages"]:
                lines.append("Top pages: " + ", ".join(f"{p['path']} ({p['views']})" for p in report["top_pages"][:3]))
            if report.get("sources"):
                lines.append("Main sources: " + ", ".join(f"{s['name'] or 'direct'} ({s['visitors']})" for s in report["sources"][:3]))
        audit = self.compliance.latest(app["id"]) if self.compliance else None
        if audit:
            lines.append(f"Compliance: {audit['score']}/100 ({audit['counts']['critical']} blocking, {audit['counts']['warning']} to improve)")
        since = (datetime.now() - timedelta(days=7)).isoformat()
        changes = [e for e in self.db.cms_activity([app["id"]], 200) if e["at"] >= since and e["ok"]]
        lines.append(f"Changes this week: {len(changes)}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _release_facts(r: dict) -> list[tuple[str, str]]:
        facts = [("Release", f"#{r['id']} ({r['trigger']})")]
        if r.get("sha"):
            facts.append(("Commit", r["sha"][:8] + (f" {r['message'].splitlines()[0]}" if r.get("message") else "")))
        if r.get("author"):
            facts.append(("Author", r["author"]))
        try:
            seconds = int((datetime.fromisoformat(r["finished_at"]) - datetime.fromisoformat(r["created_at"])).total_seconds())
            facts.append(("Duration", f"{seconds // 60} min {seconds % 60} s"))
        except (KeyError, TypeError, ValueError):
            pass
        return facts

    def tick(self, now: float | None = None) -> list[str]:
        """Failed deployments, and the weekly digest on Monday morning."""
        now = now or time.time()
        done = []
        stamp = datetime.fromtimestamp(now)
        for app in self.db.list_apps():
            raw = json.loads(self.db.get_setting(f"notify:{app['id']}") or "null")
            if not raw:
                continue
            cfg = self.site(app["id"])
            if "deploy_failed" in cfg["events"]:
                mark = self.db.get_setting(f"notify:last_failed:{app['id']}")
                recent = self.db.list_releases(app["id"], 5)
                if mark is None:  # the first look only sets the mark: old failures are not news
                    self.db.set_setting(f"notify:last_failed:{app['id']}", str(max((r["id"] for r in recent), default=0)))
                else:
                    failed = [r for r in recent if r["status"] == "failed" and r["id"] > int(mark)]
                    if failed:
                        self.db.set_setting(f"notify:last_failed:{app['id']}", str(max(r["id"] for r in failed)))
                        r = failed[0]
                        self.notify(app["id"], "deploy_failed", "Deployment failed",
                                    f"The release #{r['id']} ({r.get('message') or r['trigger']}) failed: {r.get('error') or 'see the build log'}.",
                                    facts=self._release_facts(r), pre=_log_tail(r.get("log_path")), pre_title="End of the build log")
                        done.append(f"failed:{app['id']}")
            if cfg["digest"] and stamp.weekday() == 0 and stamp.hour >= 8:
                week = stamp.strftime("%G-%V")
                if self.db.get_setting(f"notify:digest:{app['id']}") != week:
                    self.db.set_setting(f"notify:digest:{app['id']}", week)
                    self.notify(app["id"], "digest", "Weekly report", self.digest_text(app, stamp.date()))
                    done.append(f"digest:{app['id']}")
        return done
