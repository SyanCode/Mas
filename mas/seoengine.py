"""The SEO engine: for the websites only (never the services, APIs or private tools), what search engines know of
each one, what holds it back, and the parts Mas can do itself.

One site = an app with a domain that shows public pages, or a site hosted elsewhere that an administrator added
(``ext:www.example.com``: read and measured, never written to). For each: the brand people type, the searches it aims
at, the audit of its pages (mas.seo), Google Search Console and Bing Webmaster Tools (mas.searchengines).

``connect`` proves the site to an engine (a DNS record, written at the connected registrar when there is one), adds
it there and sends its sitemap. ``refresh`` reads the figures back, and ``advice`` turns them into things to do."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from mas import seo, siterules
from mas.cms import CmsError
from mas.compliance import http_fetch
from mas.config import Config
from mas.db import Database
from mas.deploy import app_resources
from mas.dns import zone_index
from mas.dnsproviders import DnsError, set_record, validate_zone
from mas.acmedns import zone_of
from mas.envcrypt import EnvError, decrypt_env, encrypt_env, load_fernet
from mas.host import Host
from mas.searchengines import BING_CNAME, Bing, Google, SearchError, indexnow, read_service_account

log = logging.getLogger(__name__)

KEYS = "seo_engines"        # encrypted: the Google key, the Bing key
SITE = "seo_site:"          # what a person chose for a site, and how far each engine is
DATA = "seo_data:"          # what the engines answered last
EXTERNAL = "seo_external"   # domains hosted elsewhere
INDEXNOW_ON, INDEXNOW_KEY = "seo_indexnow", "seo_indexnow_key"
PING = "seo_ping:"          # a release or a publication to announce
HASHES = "seo_hashes:"      # page → fingerprint of its text at the last announcement
ENGINES = ("google", "bing")
EXT = "ext:"
DAY = 86400
RETRY = 900                 # seconds between two looks at a DNS proof
MAX_TARGETS = 12
MAX_INSPECT = 12            # pages asked to Google per look (2000 a day and per site allowed)
MAX_EXTERNAL = 50
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
TEXT_RE = re.compile(r"[\x00-\x1f\x7f<>]")


def summary(view: dict) -> dict:
    """A site for an agent: the useful part of ``SeoEngine.view``, small."""
    google, bing = view["data"].get("google") or {}, view["data"].get("bing") or {}
    text = lambda i: i["title"].format_map(_Keep(i.get("vars") or {}))  # noqa: E731
    fix = lambda i: i["fix"].format_map(_Keep(i.get("vars") or {}))  # noqa: E731
    return {"domain": view["domain"], "brand": view["brand"], "targets": view["targets"], "seo_score": view["score"],
            "connected": {e: (v or {}).get("state") for e, v in view["engines"].items()},
            "todo": [{"level": i["level"], "what": text(i), "how": fix(i)} for i in view["advice"]],
            "positions": view["positions"],
            "google": {"totals_28_days": google.get("totals"), "28_days_before": google.get("previous"),
                       "pages": [{k: p.get(k) for k in ("url", "indexed", "coverage", "crawled")} for p in google.get("index", [])],
                       "searches": google.get("queries", [])[:40]} if google else None,
            "bing": {"totals_28_days": bing.get("totals"), "index": bing.get("index"), "searches": bing.get("queries", [])[:20]} if bing else None}


class _Keep(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


class SeoError(Exception):
    pass


class SeoEngine:
    def __init__(self, host: Host, config: Config, db: Database, rules, resources=None, opener=None, dns_opener=None,
                 fetch: Callable | None = None, tell: Callable[[str, str, str], object] | None = None) -> None:
        self.host, self.config, self.db, self.rules, self.resources = host, config, db, rules, resources
        self.opener, self.dns_opener = opener, dns_opener  # tests: fake engines, fake registrar
        self.fetch = fetch or http_fetch
        self.tell = tell or (lambda key, title, text: None)
        self._busy: set[str] = set()
        self._lock = threading.Lock()
        self._google: tuple[str, Google] | None = None
        if rules is not None:
            rules.indexnow = self.key_for
        if resources is not None:
            resources.keep_awake = self.wants_awake

    # -- keys of the engines -------------------------------------------------------------------------

    def _keys(self) -> dict:
        try:
            return json.loads(decrypt_env(load_fernet(self.host, self.config.secret_key_path), self.db.get_setting(KEYS)).get("json", "{}"))
        except (EnvError, ValueError):
            return {}

    def _save_keys(self, keys: dict) -> None:
        fernet = load_fernet(self.host, self.config.secret_key_path)
        self.db.set_setting(KEYS, encrypt_env(fernet, {"json": json.dumps(keys)}) if keys else None)
        self._google = None

    def google(self) -> Google | None:
        creds = self._keys().get("google")
        if not creds:
            return None
        if self._google is None or self._google[0] != creds["private_key"]:
            self._google = (creds["private_key"], Google(creds, self.opener))  # keeps its access token for an hour
        return self._google[1]

    def bing(self) -> Bing | None:
        key = (self._keys().get("bing") or {}).get("key")
        return Bing(key, self.opener) if key else None

    def set_google(self, text: str, owner: str = "") -> dict:
        creds = read_service_account(text)
        owner = owner.strip()
        if owner and not EMAIL_RE.fullmatch(owner):
            raise SeoError("the Google account is an e-mail address")
        seen = Google(creds, self.opener).sites()  # asks Google: a wrong key or an API left off is said now
        self._save_keys({**self._keys(), "google": {**creds, "owner": owner}})
        return {"email": creds["client_email"], "properties": len(seen)}

    def set_bing(self, key: str) -> dict:
        key = key.strip()
        seen = Bing(key, self.opener).sites()
        self._save_keys({**self._keys(), "bing": {"key": key}})
        return {"sites": len(seen)}

    def forget(self, engine: str) -> bool:
        keys = self._keys()
        if keys.pop(engine, None) is None:
            return False
        self._save_keys(keys)
        for site in self.sites():
            st, data = self.site_state(site["key"]), self.data(site["key"])
            st.pop(engine, None)
            data.pop(engine, None)
            self._put(SITE, site["key"], st)
            self._put(DATA, site["key"], data)
        return True

    def status(self) -> dict:
        """What is connected, without any secret."""
        keys = self._keys()
        g = keys.get("google")
        return {"google": {"email": g["client_email"], "owner": g.get("owner", ""), "project": g.get("project", "")} if g else None,
                "bing": {"connected": True} if keys.get("bing") else None, "indexnow": self.db.get_setting(INDEXNOW_ON) == "1"}

    # -- sites -----------------------------------------------------------------------------------------

    def _read(self, prefix: str, key: str) -> dict:
        try:
            value = json.loads(self.db.get_setting(prefix + key) or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def _put(self, prefix: str, key: str, value: dict) -> None:
        self.db.set_setting(prefix + key, json.dumps(value) if value else None)

    def site_state(self, key: str) -> dict:
        return self._read(SITE, key)

    def data(self, key: str) -> dict:
        return self._read(DATA, key)

    def external(self) -> list[str]:
        try:
            value = json.loads(self.db.get_setting(EXTERNAL) or "[]")
        except ValueError:
            return []
        return [d for d in value if isinstance(d, str)] if isinstance(value, list) else []

    def add_external(self, domain: str) -> str:
        name = re.sub(r"^https?://", "", domain.strip().lower()).split("/")[0]
        try:
            name = validate_zone(name)
        except DnsError as exc:
            raise SeoError(str(exc)) from None
        if any(s["domain"] == name for s in self.sites()):
            raise SeoError(f"{name} is already in the list")
        known = self.external()
        if len(known) >= MAX_EXTERNAL:
            raise SeoError(f"{MAX_EXTERNAL} external sites at most")
        self.db.set_setting(EXTERNAL, json.dumps([*known, name]))
        return EXT + name

    def remove_external(self, domain: str) -> bool:
        known = self.external()
        if domain not in known:
            return False
        self.db.set_setting(EXTERNAL, json.dumps([d for d in known if d != domain]) if len(known) > 1 else None)
        for prefix in (SITE, DATA, PING, HASHES, "seo_audit:"):
            self.db.set_setting(prefix + EXT + domain, None)
        return True

    def audit_of(self, key: str) -> dict | None:
        try:
            return json.loads(self.db.get_setting(f"seo_audit:{key}") or "null")
        except ValueError:
            return None

    def why_not(self, app: dict) -> str:
        """Why an app is no site for a search engine ('' when it is one)."""
        if not app.get("domain") or app.get("replica_of"):
            return "no-domain"
        if app.get("mode") == "stack":
            return "service"
        last = self.db.latest_compliance(app["id"])
        try:
            findings = json.loads(last["result"]).get("findings", []) if last else []
        except (ValueError, KeyError, IndexError, TypeError):
            findings = []
        if any(f.get("id") == "not-a-website" for f in findings):
            return "not-a-website"
        audit = self.audit_of(app["id"]) or {}
        hidden = {i["id"] for i in audit.get("site", [])} & {"robots-blocks"}
        home = (audit.get("pages") or [{}])[0]
        hidden |= {i["id"] for i in home.get("issues", [])} & {"noindex"}
        return "private" if hidden and not self.site_state(app["id"]).get("enabled") else ""

    def sites(self) -> list[dict]:
        out = []
        for app in self.db.list_apps():
            if self.why_not(app) in ("no-domain", "service"):
                continue
            why, st = self.why_not(app), self.site_state(app["id"])
            out.append({"key": app["id"], "name": app.get("name") or app["id"], "domain": app["domain"], "external": False,
                        "enabled": st.get("enabled", not why), "skipped": why})
        for d in self.external():
            out.append({"key": EXT + d, "name": d, "domain": d, "external": True,
                        "enabled": self.site_state(EXT + d).get("enabled", True), "skipped": ""})
        return out

    def find(self, key: str) -> dict:
        site = next((s for s in self.sites() if s["key"] == key), None)
        if site is None:
            raise SeoError("unknown site")
        return site

    def wants_awake(self, app: dict) -> bool:
        """A site that aims at a place in search must answer robots at once: a sleeping app answers 503."""
        st = self.site_state(app["id"])
        return not self.why_not(app) and st.get("enabled", True) and bool(st.get("google") or st.get("bing") or st.get("targets"))

    def configure(self, key: str, *, brand: str | None = None, targets: list[str] | None = None,
                  enabled: bool | None = None) -> dict:
        self.find(key)
        st = self.site_state(key)
        if brand is not None:
            st["brand"] = " ".join(TEXT_RE.sub(" ", brand).split())[:60]
        if targets is not None:
            clean = [" ".join(TEXT_RE.sub(" ", t).split())[:80] for t in targets]
            st["targets"] = list({seo.fold(t): t for t in reversed(clean) if seo.fold(t)}.values())[::-1][:MAX_TARGETS]
        if enabled is not None:
            st["enabled"] = enabled
        self._put(SITE, key, st)
        return st

    def view(self, key: str) -> dict:
        site, st, data = self.find(key), self.site_state(key), self.data(key)
        audit = self.audit_of(key)
        return {**site, "brand": st.get("brand", ""), "targets": st.get("targets", []),
                "engines": {e: st.get(e) for e in ENGINES}, "data": data, "at": data.get("at"),
                "score": (audit or {}).get("score"), "audit": audit, "status": self.status(),
                "positions": self.positions(st, data), "advice": self.advice(site, st, data, audit)}

    # -- audit -------------------------------------------------------------------------------------------

    def audit(self, key: str) -> dict:
        site = self.find(key)
        return self.look(key, site["domain"], "" if site["external"] else site["name"])

    def look(self, key: str, domain: str, name: str = "") -> dict:
        st = self.site_state(key)
        result = seo.audit(domain, self.fetch, st.get("brand") or name, st.get("targets", []), st.get("brand", ""))
        result["at"] = time.time()
        self.db.set_setting(f"seo_audit:{key}", json.dumps(result))
        return result

    # -- connection of a site to an engine ------------------------------------------------------------------

    def _zones(self) -> dict:
        return zone_index(self.host, self.config, self.db, self.dns_opener)[0]

    def _write(self, zones: dict, name: str, rtype: str, target: str) -> bool:
        """The proof at the registrar (added beside what is there, nothing replaced). False: no registrar for it."""
        zone = zone_of(name, list(zones))
        if zone is None:
            return False
        try:
            set_record(zones[zone], zone, name[: -len(zone)].rstrip("."), rtype, target)
        except DnsError as exc:
            raise SeoError(f"{name}: {exc}") from None
        return True

    @staticmethod
    def property_for(host: str, sites: dict[str, str]) -> str | None:
        """The closest proven property: the site's own address first, then the smallest domain around it."""
        good = {p for p, level in sites.items() if level and level != "siteUnverifiedUser"}
        if f"https://{host}/" in good:
            return f"https://{host}/"
        around = [p for p in good if p.startswith("sc-domain:") and (host == p[10:] or host.endswith("." + p[10:]))]
        return max(around, key=len) if around else None

    def _sitemap(self, key: str, domain: str) -> str | None:
        audit = self.audit_of(key) or self.audit(key)
        return audit.get("sitemap_url")

    def connect(self, key: str, engine: str) -> dict:
        """Prove the site, add it, send its sitemap. ``pending``: the DNS record is not seen yet, Mas tries again."""
        site = self.find(key)
        if engine not in ENGINES:
            raise SeoError("google or bing")
        client = self.google() if engine == "google" else self.bing()
        if client is None:
            raise SeoError("connect the engine first")
        state = (self._connect_google if engine == "google" else self._connect_bing)(client, site)
        state["at"] = time.time()
        st = self.site_state(key)
        since = (st.get(engine) or {}).get("since")
        state["since"] = since if since and state["state"] == "pending" else state["at"]
        st[engine] = state
        self._put(SITE, key, st)
        return state

    def _connect_google(self, google: Google, site: dict) -> dict:
        host = site["domain"]
        known = google.sites()
        prop = self.property_for(host, known)
        if prop is None:
            zones = self._zones()
            zone = zone_of(host, list(zones)) or host.removeprefix("www.")
            token = google.dns_token(zone)
            record = {"type": "TXT", "name": zone, "value": token}
            written = self._write(zones, zone, "TXT", token)
            owner = self._keys().get("google", {}).get("owner")
            try:
                google.verify_dns(zone, [owner] if owner else [])
            except SearchError as exc:
                if exc.status in (401, 403) or not 400 <= exc.status < 500:
                    raise
                return {"state": "pending", "record": record, "written": written, "detail": str(exc)[:300]}
            prop = f"sc-domain:{zone}"
            google.add_site(prop)
        out = {"state": "ok", "property": prop}
        return out | self._send_sitemap(site, lambda url: google.submit_sitemap(prop, url))

    def _connect_bing(self, bing: Bing, site: dict) -> dict:
        host = site["domain"]

        def mine() -> dict | None:
            same = [s for s in bing.sites() if re.sub(r"^https?://", "", s["url"]).strip("/").lower() == host]
            return next((s for s in same if s["verified"]), same[0] if same else None)

        found = mine()
        if found is None:
            bing.add_site(f"https://{host}/")
            found = mine()
            if found is None:
                raise SeoError("Bing did not keep the site: try again in a minute")
        if not found["verified"]:
            code = found["auth_code"].lower()
            name = found["dns_code"].lower().rstrip(".") or f"{code}.{host}"
            if not re.fullmatch(r"[0-9a-f]{16,64}", code) or not name.endswith("." + host.removeprefix("www.")):
                raise SeoError("Bing gave no usable verification record")
            record = {"type": "CNAME", "name": name, "value": BING_CNAME}
            written = self._write(self._zones(), name, "CNAME", BING_CNAME)
            try:
                ok, why = bing.verify(found["url"]), ""
            except SearchError as exc:
                if exc.status == 401 or exc.status >= 500:
                    raise
                ok, why = False, str(exc)[:300]
            if not ok:
                return {"state": "pending", "record": record, "written": written, "detail": why, "property": found["url"]}
        out = {"state": "ok", "property": found["url"]}
        return out | self._send_sitemap(site, lambda url: bing.submit_sitemap(found["url"], url))

    def _send_sitemap(self, site: dict, send: Callable[[str], None]) -> dict:
        url = self._sitemap(site["key"], site["domain"])
        if not url:
            return {"sitemap": None}
        try:
            send(url)
        except SearchError as exc:  # the site is connected all the same
            return {"sitemap": url, "sitemap_error": str(exc)[:300]}
        return {"sitemap": url}

    def optimize(self, app: dict, fixes: list[str] | None = None) -> tuple[list[str], dict]:
        """Write what the last look found missing in the nginx site (robots.txt, sitemap, one address)."""
        app_id = app["id"]
        last = self.audit_of(app_id) or self.look(app_id, app["domain"], app["name"])
        cfg = self.rules.get(app_id)
        if fixes is None:
            fixes = siterules.needed(cfg, last, app["domain"], self.rules.aliases(app))
        collections: list[dict] = []
        if "sitemap" in fixes:
            try:
                collections = self.rules.cms.load(app_id)["collections"]
            except CmsError:
                collections = []
        new = siterules.optimized(cfg, fixes, app["domain"], last.get("paths", []), collections)
        state = self.rules.put(app_id, new)
        self.db.set_setting(f"seo_audit:{app_id}", None)  # what it said is out of date: look again
        return fixes, state

    def boost(self, key: str) -> list[dict]:
        site, steps = self.find(key), []

        def step(name: str, fn: Callable[[], object]) -> None:
            try:
                result = fn()
                steps.append({"step": name, "ok": True, "detail": str(result or "")[:300]})
            except Exception as exc:  # noqa: BLE001 - said in the answer; the other steps still help
                log.info("SEO step %s of %s: %s", name, key, exc)
                steps.append({"step": name, "ok": False, "detail": str(exc)[:300]})

        if not site["external"]:
            app = self.db.get_app(key)
            if self.rules.maintenance.supported(app):
                self.audit(key)
                step("files", lambda: ", ".join(self.optimize(app)[0]))
            if self._sleeps(app) and self.resources is not None:
                step("awake", lambda: self.resources.stay_awake(key))
        for engine, client in (("google", self.google()), ("bing", self.bing())):
            if client is not None:
                step(engine, lambda e=engine: self.connect(key, e)["state"])
        step("look", lambda: self.refresh(key) and "")
        return steps

    # -- figures ---------------------------------------------------------------------------------------------

    def refresh(self, key: str) -> dict:
        """Audit the pages, then ask each engine the site is connected to."""
        with self._lock:
            if key in self._busy:
                raise SeoError("this site is already being looked at")
            self._busy.add(key)
        try:
            site, before = self.find(key), self.data(key)
            audit = self.audit(key)
            st, data = self.site_state(key), {"at": time.time()}
            for engine, client, read in (("google", self.google(), self._read_google), ("bing", self.bing(), self._read_bing)):
                link = st.get(engine)
                if client is None or not link or link.get("state") != "ok":
                    continue
                try:
                    data[engine] = read(client, link["property"], site, audit)
                except SearchError as exc:  # yesterday's figures stay, with the reason
                    data[engine] = {**(before.get(engine) or {}), "error": str(exc)[:300]}
            self._put(DATA, key, data)
            self._lost(site, before, data)
            return data
        finally:
            self._busy.discard(key)

    def _read_google(self, google: Google, prop: str, site: dict, audit: dict) -> dict:
        host = site["domain"]
        end = datetime.now(timezone.utc).date() - timedelta(days=3)  # later days are not final yet
        start = end - timedelta(days=27)
        ask = lambda a, b, dims, n=500: google.analytics(prop, a.isoformat(), b.isoformat(), host, dims, n)  # noqa: E731
        empty = {"clicks": 0, "impressions": 0, "ctr": 0, "position": 0}
        total = lambda rows: {k: rows[0][k] for k in empty} if rows else dict(empty)  # noqa: E731
        now = total(ask(start, end, []))
        old = total(ask(start - timedelta(days=28), start - timedelta(days=1), []))
        row = lambda r, name: {name: r["keys"][0] if r["keys"] else "", **{k: r[k] for k in empty}}  # noqa: E731
        pages = []
        urls = [u for u in audit.get("urls", []) if self._inside(u, prop, host)] or [f"https://{host}/"]
        for url in urls[:MAX_INSPECT]:
            try:
                pages.append(google.inspect(prop, url))
            except SearchError as exc:
                if exc.status == 429:
                    break
                pages.append({"url": url, "indexed": None, "coverage": str(exc)[:200], "link": ""})
        return {"from": start.isoformat(), "to": end.isoformat(), "totals": now, "previous": old,
                "queries": [row(r, "query") for r in ask(start, end, ["query"])],
                "pages": [row(r, "page") for r in ask(start, end, ["page"], 50)],
                "days": [row(r, "date") for r in ask(start, end, ["date"])],
                "index": pages, "sitemaps": [s for s in google.sitemaps(prop) if f"//{host}/" in s["url"]]}

    @staticmethod
    def _inside(url: str, prop: str, host: str) -> bool:
        return url.startswith(f"https://{host}/") and (prop.startswith("sc-domain:") or url.startswith(prop))

    def _read_bing(self, bing: Bing, prop: str, site: dict, audit: dict) -> dict:
        rows = [r for r in bing.queries(prop) if r["at"]]
        last = max((r["at"] for r in rows), default=0)
        merged: dict[str, dict] = {}
        totals = {"clicks": 0, "impressions": 0}
        for r in rows:
            if r["at"] <= last - 28 * DAY:
                continue
            m = merged.setdefault(r["query"], {"query": r["query"], "clicks": 0, "impressions": 0, "sum": 0.0})
            m["clicks"] += r["clicks"]
            m["impressions"] += r["impressions"]
            m["sum"] += r["position"] * r["impressions"]
            totals["clicks"] += r["clicks"]
            totals["impressions"] += r["impressions"]
        queries = [{"query": m["query"], "clicks": m["clicks"], "impressions": m["impressions"],
                    "position": round(m["sum"] / m["impressions"], 1) if m["impressions"] else 0} for m in merged.values()]
        queries.sort(key=lambda m: (-m["clicks"], -m["impressions"]))
        return {"to": datetime.fromtimestamp(last, timezone.utc).date().isoformat() if last else None, "totals": totals,
                "queries": queries[:500], "index": bing.in_index(prop), "sitemaps": bing.sitemaps(prop)}

    def _lost(self, site: dict, before: dict, data: dict) -> None:
        """A page that was in Google and no longer is: said at once, it is where the visits go."""
        was = {p["url"] for p in (before.get("google") or {}).get("index", []) if p.get("indexed")}
        gone = [p for p in (data.get("google") or {}).get("index", []) if p.get("indexed") is False and p["url"] in was]
        if gone:
            self.db.audit("seo", "seo-deindexed", False, service_id=site["key"], detail=", ".join(p["url"] for p in gone)[:500])
            try:
                self.tell(site["key"], "Pages left Google's index",
                          "\n".join(f"{p['url']}: {p['coverage'] or 'no reason given'}" for p in gone[:10]))
            except Exception:  # noqa: BLE001 - the figures are kept whatever happens to the message
                log.exception("de-indexed pages of %s not announced", site["key"])

    # -- what to do ----------------------------------------------------------------------------------------------

    @staticmethod
    def positions(st: dict, data: dict) -> list[dict]:
        """Where the site stands for its brand and for each search it aims at (None: not shown at all)."""
        out = []
        wanted = ([("brand", st["brand"])] if st.get("brand") else []) + [("target", t) for t in st.get("targets", [])]
        for kind, text in wanted:
            row: dict = {"kind": kind, "query": text}
            for engine in ENGINES:
                src = data.get(engine)
                if not src or "queries" not in src:
                    row[engine] = None
                    continue
                same = [q for q in src["queries"] if seo.fold(q["query"]) == seo.fold(text)]
                shown = sum(q["impressions"] for q in same)
                row[engine] = {"impressions": shown, "clicks": sum(q["clicks"] for q in same),
                               "position": round(sum(q["position"] * q["impressions"] for q in same) / shown, 1) if shown else None}
            out.append(row)
        return out

    def advice(self, site: dict, st: dict, data: dict, audit: dict | None) -> list[dict]:
        """The most useful things to do, first ones first. Texts are translated by the dashboard."""
        out: list[dict] = []
        add = lambda *a, link="", **v: out.append(seo.issue(*a, **v) | ({"link": link} if link else {}))  # noqa: E731
        google, bing = data.get("google") or {}, data.get("bing") or {}
        status = self.status()
        for engine, label in (("google", "Google"), ("bing", "Bing")):
            if status[engine] and not st.get(engine):
                add("not-connected", "warn", "The site is not connected to {engine}",
                    "Connect it below: Mas proves the domain, adds the site and sends the sitemap.", engine=label)
        for page in google.get("index", []):
            if page.get("indexed") is False:
                add("not-indexed", "error", "Not in Google: {url}", "Google says: {why}. Fix the cause, then open Search Console and press “Request indexing”.",
                    link=page.get("link", ""), url=page["url"], why=page["coverage"] or "—")
        for sm in google.get("sitemaps", []):
            if sm["errors"]:
                add("sitemap-errors", "error", "Google finds {n} errors in the sitemap", "Open the sitemap report of Search Console.", n=sm["errors"])
        for row in self.positions(st, data):
            g = row.get("google")
            if g is None:
                continue
            q = row["query"]
            if row["kind"] == "brand" and (g["position"] is None or g["position"] > 3):
                add("brand-unknown", "warn", "Google does not link “{query}” to this site yet",
                    "Spell the name the same way everywhere (title, WebSite data, Google Business Profile, social profiles) and get "
                    "it cited with a link: a rare name is corrected into a common one until enough pages use it.", query=q)
            elif row["kind"] == "target" and g["position"] is None:
                add("target-absent", "warn", "Never shown for “{query}”",
                    "Give this search a page or a section that answers it fully, with its words in the title and the h1.", query=q)
            elif row["kind"] == "target" and g["position"] > 10:
                add("target-far", "warn", "“{query}”: position {n}, after the first page",
                    "Complete the page (questions, prices, place, examples), link to it from the others and get local links.", query=q, n=g["position"])
            elif row["kind"] == "target" and g["position"] > 3:
                add("target-near", "info", "“{query}”: position {n}, close to the top",
                    "A better title, reviews and a few links can win the last places.", query=q, n=g["position"])
        named = {seo.fold(t) for t in [st.get("brand", ""), *st.get("targets", [])]}
        rows = [q for q in google.get("queries", []) if seo.fold(q["query"]) not in named]
        for q in sorted((q for q in rows if q["impressions"] >= 20 and 8 <= q["position"] <= 20), key=lambda q: -q["impressions"])[:5]:
            add("almost", "info", "“{query}” is within reach: position {n}, seen {seen} times",
                "Strengthen the page that shows up for it, or add this search to the targets.", query=q["query"], n=q["position"], seen=q["impressions"])
        for q in sorted((q for q in google.get("queries", []) if q["impressions"] >= 100 and q["position"] <= 8 and q["ctr"] < 0.02),
                        key=lambda q: -q["impressions"])[:3]:
            add("low-ctr", "info", "“{query}” is seen {seen} times and rarely clicked",
                "Rewrite the title and the description: say what the visitor gets.", query=q["query"], seen=q["impressions"])
        now, old = google.get("totals", {}).get("clicks", 0), google.get("previous", {}).get("clicks", 0)
        if old >= 20 and now < old * 0.7:
            add("clicks-down", "warn", "Clicks from Google are down: {now}, {old} the month before", "Look at the pages and searches that lost the most.", now=now, old=old)
        if bing.get("index") and not bing["index"].get("pages"):
            add("bing-empty", "warn", "Bing holds no page of this site", "Send the sitemap and turn IndexNow on: Bing usually reads the pages within a few days.")
        if not site["external"]:
            app = self.db.get_app(site["key"]) or {}
            if self._sleeps(app):
                add("sleeps", "warn", "The app sleeps: search robots get an error while it wakes up",
                    "Turn sleep off for this site in its resources: a robot that gets errors comes back less often.")
        if not st.get("targets") and not st.get("brand"):
            add("no-target", "info", "Mas does not know what this site should be found for",
                "Write its name and the searches it aims at: they are followed and checked on the pages.")
        weight = {"error": 0, "warn": 1, "info": 2}
        return sorted(out, key=lambda i: weight[i["level"]])[:30]

    @staticmethod
    def _sleeps(app: dict) -> bool:
        return bool(app_resources(app).get("sleep_after_min"))

    # -- IndexNow -----------------------------------------------------------------------------------------------------

    def key_for(self, app: dict) -> str:
        if self.db.get_setting(INDEXNOW_ON) != "1" or self.why_not(app) or not self.site_state(app["id"]).get("enabled", True):
            return ""
        return self.db.get_setting(INDEXNOW_KEY) or ""

    def set_indexnow(self, on: bool) -> None:
        """The key is served by nginx at the root of each site; a site hosted elsewhere goes through the Bing API."""
        before = self.db.get_setting(INDEXNOW_ON)
        if on and not self.db.get_setting(INDEXNOW_KEY):
            self.db.set_setting(INDEXNOW_KEY, secrets.token_hex(16))
        self.db.set_setting(INDEXNOW_ON, "1" if on else None)
        try:
            self.rules.maintenance.apply()
        except Exception:
            self.db.set_setting(INDEXNOW_ON, before)  # nginx refused the files: nothing changed
            raise

    def changed(self, app: dict, release: dict | None = None, live: bool = True) -> None:
        """A release went live or content was published: its changed pages are announced at the next tick."""
        if live and not self.why_not(app):
            self.db.set_setting(PING + app["id"], str(time.time()))

    def announce(self, key: str) -> list[str]:
        """Tell the engines about the pages whose text really changed since the last time."""
        site, st = self.find(key), self.site_state(key)
        app = None if site["external"] else self.db.get_app(key)
        index_key = self.key_for(app) if app and self.rules.maintenance.supported(app) else ""
        bing, link = self.bing(), st.get("bing") or {}
        if not index_key and not (bing and link.get("state") == "ok"):
            return []
        audit = self.audit(key)
        old, new, urls = self._read(HASHES, key), {}, []
        for url in audit.get("urls", [])[:50]:
            resp = self.fetch(url)
            if resp.status != 200:
                continue
            page = seo.read(resp.text)
            text = "\n".join([page.title, page.meta.get("description", ""), *page.text])
            new[url] = hashlib.sha256(text.encode()).hexdigest()[:16]
            if old.get(url) != new[url]:
                urls.append(url)
        if urls:
            if index_key:
                indexnow(site["domain"], index_key, urls, self.opener)
            else:
                bing.submit_urls(link["property"], urls)
            self.db.audit("seo", "seo-announce", True, service_id=key, detail=f"{len(urls)} page(s)")
        self._put(HASHES, key, new)
        return urls

    # -- on its own -----------------------------------------------------------------------------------------------------

    def tick(self, now: float | None = None) -> str | None:
        """One thing per call: a proof to check again, a change to announce, or the daily look at a site."""
        now = now or time.time()
        sites = [s for s in self.sites() if s["enabled"]]
        for s in sites:
            st = self.site_state(s["key"])
            for engine in ENGINES:
                link = st.get(engine) or {}
                if link.get("state") == "pending" and now - link.get("at", 0) > RETRY and now - link.get("since", now) < 7 * DAY:
                    try:
                        self.connect(s["key"], engine)
                    except (SearchError, SeoError) as exc:
                        st[engine] = {**link, "at": now, "detail": str(exc)[:300]}
                        self._put(SITE, s["key"], st)
                    return f"{engine}:{s['key']}"
        for s in sites:
            at = float(self.db.get_setting(PING + s["key"]) or 0)
            if at and now - at > 120:  # the new release has settled
                self.db.set_setting(PING + s["key"], None)
                try:
                    self.announce(s["key"])
                except (SearchError, SeoError) as exc:
                    log.info("changes of %s not announced: %s", s["key"], exc)
                return f"announce:{s['key']}"
        for s in sites:
            st = self.site_state(s["key"])
            if not any((st.get(e) or {}).get("state") == "ok" for e in ENGINES) and not st.get("targets") and not s["external"]:
                continue
            tried = float(self.db.get_setting("seo_tried:" + s["key"]) or 0)
            if now - max(tried, self.data(s["key"]).get("at", 0)) > DAY:
                self.db.set_setting("seo_tried:" + s["key"], str(now))
                try:
                    self.refresh(s["key"])
                except (SearchError, SeoError) as exc:
                    log.info("daily SEO look at %s: %s", s["key"], exc)
                return f"refresh:{s['key']}"
        return None
