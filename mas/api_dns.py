"""API routes for DNS: connect registrars, choose this server's IPs, write records, link a domain to an app."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import time
from collections.abc import Callable

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from mas.config import Config
from mas.db import Database
from mas.deploy import DOMAIN_RE, Deployer, domain_conflict, vhost_paths
from mas.dns import IPV4_KEY, IPV6_KEY, load_providers, save_providers, server_ips, zone_index
from mas.domains import aliases_for, point_www
from mas.dnsproviders import (
    ANY_TYPES, PROVIDERS, WRITABLE_TYPES, DnsConflict, DnsError, Opener, Provider, catalog, fqdn, make_provider, point_domain,
    set_record, validate_record_name, validate_subdomain, validate_target, validate_zone,
)
from mas.health import guess_public_ip
from mas.host import Host
from mas.maildns import MailDnsError, point_mail, read_domain
from mas.ovh import OvhError, validate_ip
from mas.stacks import StackError, StackManager

ZONES_TTL = 60
WILD_JOBS = "certwild:jobs"


class ConnectProvider(BaseModel):
    type: str = Field(max_length=30)
    credentials: dict[str, str]


class DnsSettings(BaseModel):
    ipv4: str | None = Field(default=None, max_length=64)
    ipv6: str | None = Field(default=None, max_length=64)


class RecordBody(BaseModel):
    zone: str = Field(max_length=253)
    subdomain: str = Field(default="", max_length=200)
    overwrite: bool = False


class SetRecord(BaseModel):
    zone: str = Field(max_length=253)
    subdomain: str = Field(default="", max_length=200)
    type: str = Field(max_length=10)
    target: str | None = Field(default=None, max_length=4096)  # A/AAAA: empty = this server's IP
    overwrite: bool = False


class MailDns(BaseModel):
    app_id: str = Field(max_length=100)  # the SXN Mail service
    domain: str = Field(max_length=253)
    replace: bool = False


class Wildcard(BaseModel):
    domain: str = Field(max_length=253)


class LinkDomain(BaseModel):
    zone: str | None = Field(default=None, max_length=253)  # a connected zone; None = manual domain
    subdomain: str = Field(default="", max_length=200)
    domain: str | None = Field(default=None, max_length=253)
    overwrite: bool = False


def register(
    app: FastAPI,
    *,
    host: Host,
    config: Config,
    db: Database,
    current_session: Callable,
    deployer: Deployer,
    stacks: StackManager | None = None,
    opener: Opener | None = None,
) -> None:
    cache: dict = {}

    def zones() -> dict[str, Provider]:
        if cache.get("at", 0) + ZONES_TTL < time.time():
            index, errors = zone_index(host, config, db, opener)
            cache.update(at=time.time(), index=index, errors=errors)
        return cache["index"]

    def provider_for(zone: str) -> tuple[str, Provider]:
        try:
            zone = validate_zone(zone)
        except DnsError as exc:
            raise HTTPException(400, str(exc)) from None
        index = zones()
        if zone not in index:
            raise HTTPException(404, f"{zone} is not in a connected DNS account")
        return zone, index[zone]

    def ips() -> tuple[str, str | None]:
        ipv4, ipv6 = server_ips(db, config)
        if not ipv4:
            raise HTTPException(409, "set this server's public IPv4 first (Settings → Domains)")
        return ipv4, ipv6

    def dns_call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except DnsConflict as exc:
            raise HTTPException(409, f"{exc.kind}: {exc}") from None
        except DnsError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.get("/api/dns/status")
    async def dns_status(_=Depends(current_session)) -> dict:
        ipv4, ipv6 = server_ips(db, config)
        connected = load_providers(host, config, db)
        out = {
            "providers": [{"type": t, "label": PROVIDERS[t].label, "account": e.get("account")}
                          for t, e in connected.items() if t in PROVIDERS],
            "catalog": catalog(), "ipv4": ipv4, "ipv6": ipv6, "suggested_ipv4": None,
        }
        if not ipv4:
            out["suggested_ipv4"] = await asyncio.to_thread(guess_public_ip, host)
        return out

    @app.post("/api/dns/providers")
    async def connect_provider(body: ConnectProvider, s=Depends(current_session)) -> dict:
        if body.type not in PROVIDERS:
            raise HTTPException(400, f"unknown provider; supported: {', '.join(PROVIDERS)}")
        allowed = {f.name for f in PROVIDERS[body.type].fields}
        creds = {k: v.strip() for k, v in body.credentials.items() if k in allowed and len(v) <= 500}
        try:
            provider = make_provider(body.type, creds, opener)
        except DnsError as exc:
            raise HTTPException(400, str(exc)) from None
        account = await asyncio.to_thread(dns_call, provider.verify)
        found = await asyncio.to_thread(dns_call, provider.zones)
        connected = load_providers(host, config, db)
        connected[body.type] = {"creds": creds, "account": account}
        save_providers(host, config, db, connected)
        cache.clear()
        db.audit(s.username, "dns-connect", True, detail=f"{provider.label} {account} ({len(found)} zone(s))")
        return {"ok": True, "account": account, "zones": found}

    @app.delete("/api/dns/providers/{ptype}")
    def disconnect_provider(ptype: str, s=Depends(current_session)) -> dict:
        connected = load_providers(host, config, db)
        if connected.pop(ptype, None) is None:
            raise HTTPException(404, "not connected")
        save_providers(host, config, db, connected)
        cache.clear()
        db.audit(s.username, "dns-disconnect", True, detail=ptype)
        return {"ok": True}

    @app.put("/api/dns/settings")
    def dns_settings(body: DnsSettings, s=Depends(current_session)) -> dict:
        try:
            ipv4, ipv6 = validate_ip(body.ipv4, 4), validate_ip(body.ipv6, 6)
        except OvhError as exc:
            raise HTTPException(400, str(exc)) from None
        db.set_setting(IPV4_KEY, ipv4)
        db.set_setting(IPV6_KEY, ipv6)
        db.audit(s.username, "dns-settings", True, detail=f"ipv4={ipv4} ipv6={ipv6}")
        return {"ipv4": ipv4, "ipv6": ipv6}

    # domain -> the last request of a wildcard certificate (state, detail), kept across restarts of Mas: a request
    # still "running" when Mas starts was cut by the restart (certbot ran inside it)
    try:
        wild_jobs: dict[str, dict] = json.loads(db.get_setting(WILD_JOBS) or "{}")
    except ValueError:
        wild_jobs = {}
    for job in wild_jobs.values():
        if job.get("state") == "running":
            job.update(state="failed", detail="Mas restarted during the request: ask again")

    def save_jobs() -> None:
        db.set_setting(WILD_JOBS, json.dumps(wild_jobs))

    @app.get("/api/dns/wildcard")
    async def wildcard_list(_=Depends(current_session)) -> dict:
        from mas.acmedns import listing
        return {"certificates": await asyncio.to_thread(listing, host), "jobs": wild_jobs}

    @app.post("/api/dns/wildcard")
    async def wildcard_request(body: Wildcard, s=Depends(current_session)) -> dict:
        """*.domain through DNS-01 with the connected provider: certbot runs in the background (a minute or two)."""
        import threading

        from mas.acme import AcmeError
        from mas.acmedns import AcmeDnsError, certbot_argv, issue, zone_of
        domain = body.domain.strip().lower().removeprefix("*.")
        try:
            certbot_argv(host, config, domain)
        except (AcmeDnsError, AcmeError) as exc:
            raise HTTPException(400, str(exc)) from None
        index = await asyncio.to_thread(zones)
        if zone_of(domain, list(index)) is None:
            raise HTTPException(404, f"{domain} is not in a connected DNS account")
        if wild_jobs.get(domain, {}).get("state") == "running":
            raise HTTPException(409, f"*.{domain} is already being requested")
        wild_jobs[domain] = {"state": "running", "detail": "", "at": int(time.time())}
        save_jobs()

        def run() -> None:
            try:
                ok, out = issue(host, config, domain)
            except Exception as exc:  # noqa: BLE001 - reported on the page, never lost in a thread
                ok, out = False, str(exc)
            wild_jobs[domain] = {"state": "ok" if ok else "failed", "detail": "" if ok else out[-600:],
                                 "at": int(time.time())}
            save_jobs()
            db.audit(s.username, "cert-wildcard", ok, detail=f"*.{domain}")

        threading.Thread(target=run, name=f"mas-wildcard-{domain}", daemon=True).start()
        return {"ok": True, "domain": domain, "wait": int(config.acme_dns_wait) * 2 + 30}

    @app.get("/api/dns/zones")
    async def dns_zones(_=Depends(current_session)) -> list[dict]:
        index = await asyncio.to_thread(zones)
        return [{"zone": z, "provider": p.type, "label": p.label} for z, p in sorted(index.items())]

    @app.get("/api/dns/check")
    async def dns_check(zone: str, subdomain: str = "", _=Depends(current_session)) -> dict:
        zone, provider = await asyncio.to_thread(provider_for, zone)
        try:
            sub = validate_subdomain(subdomain)
        except DnsError as exc:
            raise HTTPException(400, str(exc)) from None
        records = await asyncio.to_thread(dns_call, provider.records, zone, sub)
        name = fqdn(zone, sub)
        here = set(server_ips(db, config)) - {None}
        used_by_app = next((a["id"] for a in db.list_apps() if a["domain"] == name), None)
        conflict = await asyncio.to_thread(domain_conflict, host, name, set())
        return {
            "domain": name,
            "provider": provider.label,
            "records": [{"type": r["type"], "target": r["target"]} for r in records],
            "points_here": any(r["target"] in here for r in records),
            "points_elsewhere": any(r["type"] in ("A", "AAAA") and r["target"] not in here for r in records),
            "cname": any(r["type"] == "CNAME" for r in records),
            "used_by": used_by_app or conflict,
        }

    async def token_new_name_only(s, zone: str, subdomain: str) -> None:
        """An API token only writes names that have no record yet. Adding an AAAA beside an A served elsewhere (or
        a TXT proof beside a site's records) takes the name over as surely as replacing it: IPv6 visitors, and a
        certificate authority checking over IPv6, would reach whoever the token holder points it to."""
        if s.token_id is None:
            return
        zone, provider = await asyncio.to_thread(provider_for, zone)
        try:
            sub = validate_record_name(subdomain)
        except DnsError as exc:
            raise HTTPException(400, str(exc)) from None
        found = await asyncio.to_thread(dns_call, provider.records, zone, sub, ANY_TYPES)
        if found:
            kinds = ", ".join(sorted({r["type"] for r in found}))
            raise HTTPException(403, f"{fqdn(zone, sub)} already has {kinds} records: an API token only writes names "
                                     "that have none yet (change this one from the dashboard)")

    async def create_records(zone: str, subdomain: str, overwrite: bool, s=None) -> dict:
        zone, provider = await asyncio.to_thread(provider_for, zone)
        ipv4, ipv6 = ips()
        result = await asyncio.to_thread(dns_call, point_domain, provider, zone, subdomain, ipv4, ipv6, overwrite)
        # A root domain brings its www (never overwritten: a www pointing elsewhere is reported, not changed).
        if s is not None and s.token_id is not None and not subdomain.strip().strip("."):
            try:  # an API token adds a www only where there is none (not an A beside a www served elsewhere)
                await token_new_name_only(s, zone, "www")
            except HTTPException:
                result["changes"].append("www: already has records (not changed with an API token)")
                return result
        result["changes"] += await asyncio.to_thread(point_www, provider, zone, subdomain.strip().strip("."),
                                                     ipv4, ipv6)
        return result

    @app.post("/api/dns/records")
    async def records(body: RecordBody, s=Depends(current_session)) -> dict:
        if s.token_id is not None and body.overwrite:
            raise HTTPException(403, "an API token adds records, it never replaces them: overwrite from the dashboard")
        await token_new_name_only(s, body.zone, body.subdomain)
        result = await create_records(body.zone, body.subdomain, body.overwrite)
        db.audit(s.username, "dns-record", True,
                 detail=f"{result['domain']} ({result['provider']}): {'; '.join(result['changes'])}")
        return result

    @app.get("/api/dns/records")
    async def list_records(zone: str, subdomain: str = "", _=Depends(current_session)) -> dict:
        """Every A, AAAA, CNAME and TXT record of one name, whether or not an app uses it."""
        zone, provider = await asyncio.to_thread(provider_for, zone)
        try:
            sub = validate_record_name(subdomain)
        except DnsError as exc:
            raise HTTPException(400, str(exc)) from None
        found = await asyncio.to_thread(dns_call, provider.records, zone, sub, WRITABLE_TYPES)
        return {"domain": fqdn(zone, sub), "provider": provider.label,
                "records": [{"type": r["type"], "target": r["target"]} for r in found]}

    MAIL_AUTH_LABELS = {"_domainkey", "_dmarc", "_mta-sts", "_smtp", "_tls", "_bimi"}

    @app.post("/api/dns/record")
    async def write_record(body: SetRecord, s=Depends(current_session)) -> dict:
        """One record on a connected zone, with no app involved (a mail server name, a DKIM key…)."""
        zone, provider = await asyncio.to_thread(provider_for, body.zone)
        rtype = body.type.strip().upper()
        target = (body.target or "").strip()
        if not target and rtype in ("A", "AAAA"):
            ipv4, ipv6 = ips()
            target = ipv4 if rtype == "A" else ipv6
            if not target:
                raise HTTPException(409, "set this server's public IPv6 first (Settings → Domains)")
        try:
            validate_record_name(body.subdomain)
            target = validate_target(rtype, target)
        except DnsError as exc:
            raise HTTPException(400, str(exc)) from None
        if s.token_id is not None:
            # a leaked token must not repoint a name served elsewhere (the dashboard, mail) nor prove a domain
            if body.overwrite:
                raise HTTPException(403, "an API token adds records, it never replaces them: overwrite from the "
                                         "dashboard")
            labels = body.subdomain.strip().lower().split(".")
            if "_acme-challenge" in labels or "*" in labels:
                # A wildcard covers _acme-challenge too: a CNAME there lets its target get certificates for the
                # whole zone (the dashboard, mail) through DNS-01.
                raise HTTPException(403, "an API token cannot write wildcards nor certificate challenges")
            if rtype in ("A", "AAAA") and ipaddress.ip_address(target) not in {
                    ipaddress.ip_address(ip) for ip in ips() if ip}:
                raise HTTPException(403, "an API token points names at this server only")
            if rtype == "CNAME":
                # a CNAME to any host hands the name to that host's owner (certificates, phishing, cookies of
                # the parent domain), as an A record elsewhere would: only names of the connected zones
                aim = target.rstrip(".").lower()
                connected = await asyncio.to_thread(lambda: list(zones()))
                if not any(aim == z or aim.endswith("." + z) for z in connected):
                    raise HTTPException(403, "an API token points a CNAME at a name of a connected zone only: "
                                             "add this one from the server (mas dns set)")
            if any(label in MAIL_AUTH_LABELS for label in labels):
                # a DKIM key or a DMARC policy decides who may send mail as the domain: chosen by a person
                raise HTTPException(403, "an API token cannot write mail authentication records (DKIM, DMARC, "
                                         "MTA-STS, TLS reports): add them from the server with mas dns set")
            await token_new_name_only(s, body.zone, body.subdomain)
        result = await asyncio.to_thread(dns_call, set_record, provider, zone, body.subdomain, rtype, target,
                                         body.overwrite)
        db.audit(s.username, "dns-record", True,
                 detail=f"{result['domain']} ({result['provider']}): {'; '.join(result['changes'])}")
        return result

    @app.post("/api/dns/mail")
    async def mail_records(body: MailDns, s=Depends(current_session)) -> dict:
        """MX, SPF, DKIM and DMARC of a domain of this server's SXN Mail. Open to write tokens, unlike a mail record
        written by hand: no value comes from the caller, and a person added the domain and its mailbox in the admin.
        What is already there is only replaced with ``replace``, never deleted."""
        target = db.get_app(body.app_id)
        if target is None or target["mode"] != "stack" or stacks is None:
            raise HTTPException(404, f"unknown service {body.app_id}")
        zone, provider = await asyncio.to_thread(provider_for, body.domain)

        def work() -> dict:
            template, _ = stacks.template_of(target)
            if template.id != "sxnmail":
                raise HTTPException(400, f"{body.app_id} is not an SXN Mail server")
            ctx = stacks.ctx(target)
            if ctx.ports.get("smtp", 25) != 25:
                raise HTTPException(409, "this mail server does not receive on port 25: other servers could not reach it")
            mail = read_domain(lambda argv: stacks.exec(target, "mail", argv), ctx.domain, zone)
            return point_mail(provider, mail, body.replace)
        try:
            result = await asyncio.to_thread(dns_call, work)
        except (MailDnsError, StackError) as exc:
            raise HTTPException(409, str(exc)) from None
        if result["changes"]:
            db.audit(s.username, "dns-mail", True, service_id=body.app_id,
                     detail=f"{zone} ({result['provider']}): {'; '.join(result['changes'])}")
        return result

    @app.post("/api/apps/{app_id}/domain")
    async def link_domain(app_id: str, body: LinkDomain, s=Depends(current_session)) -> dict:
        target = db.get_app(app_id)
        if target is None:
            raise HTTPException(404, f"unknown app {app_id}")
        if target["mode"] != "managed":
            raise HTTPException(400, "an adopted service keeps its own nginx vhost and domain")
        try:
            name = fqdn(validate_zone(body.zone), validate_subdomain(body.subdomain)) if body.zone \
                else (body.domain or "").strip().lower()
        except DnsError as exc:
            raise HTTPException(400, str(exc)) from None
        if not DOMAIN_RE.fullmatch(name):
            raise HTTPException(400, f"invalid domain: {name or '(empty)'}")
        other = next((a["id"] for a in db.list_apps() if a["domain"] == name and a["id"] != app_id), None)
        if other:
            raise HTTPException(409, f"{name} is already used by app {other}")
        conflict = await asyncio.to_thread(domain_conflict, host, name, set(vhost_paths(app_id)))
        if conflict:
            raise HTTPException(409, f"{name} is already served by {conflict}")

        if body.zone and body.overwrite and s.token_id is not None:
            raise HTTPException(403, "an API token cannot replace the records of a name: overwrite from the dashboard")
        if body.zone and s.token_id is not None and getattr(s, "apps", None):
            # a token limited to some apps stays off the registrar's zones (names unrelated to its apps)
            raise HTTPException(403, "a token limited to some apps links a domain without writing DNS records: "
                                     "create the records, or link it from the dashboard")
        changes: list[str] = []
        if body.zone:
            await token_new_name_only(s, body.zone, body.subdomain)
            changes = (await create_records(body.zone, body.subdomain, body.overwrite, s))["changes"]
        aliases = aliases_for(db, app_id, name, json.loads(target.get("aliases") or "[]"), old_domain=target["domain"])
        db.update_app(app_id, domain=name, aliases=json.dumps(aliases) if aliases else None)
        db.audit(s.username, "app-domain", True,
                 detail=f"{app_id} → {name}" + (f" ({'; '.join(changes)})" if changes else ""))
        rid = deployer.enqueue(app_id, "manual", s.username)
        return {"domain": name, "changes": changes, "release_id": rid}
