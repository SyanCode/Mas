"""The SEO engine: Google Search Console and Bing Webmaster Tools (fakes), DNS proofs, figures, advice, rights."""

from __future__ import annotations

import base64
import json
import os
import time
from urllib.parse import parse_qs, unquote, urlparse

import pytest
import server
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from test_api_tokens import make
from test_cms import PASSWORD, login
from test_dns import CREDS, FakeOvh
from test_seo_rules import html, page

from mas import auth, seo, siterules, templates
from mas.api import create_app
from mas.compliance import Response
from mas.config import Config
from mas.db import Database
from mas.deploy import vhost_paths
from mas.dns import save_providers
from mas.host import FixtureHost
from mas.searchengines import Bing, Google, SearchError, read_service_account
from mas.siterules import nginx_rules

RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = RSA.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
SA = "mas@proj.iam.gserviceaccount.com"
KEYFILE = json.dumps({"type": "service_account", "client_email": SA, "private_key": PEM, "project_id": "proj",
                      "token_uri": "https://evil.example/token"})
BING_KEY = "b1n9" * 8
CODE = "ab12cd34" * 4


class Engines:
    """Google and Bing as they answer, with what they were asked."""

    def __init__(self, dns):
        self.dns, self.calls = dns, []
        self.google_sites: dict[str, str] = {}
        self.bing_sites: dict[str, bool] = {}
        self.queries = [["kinésiologue marseille", 3, 120, 0.025, 14.2], ["sxnweb", 5, 6, 0.8, 1.0]]
        self.indexed = True

    def txt(self):
        return [r["target"].strip('"') for r in self.dns.records.values() if r["fieldType"] == "TXT"]

    def __call__(self, method, url, headers, body):
        u = urlparse(url)
        self.calls.append((method, u.netloc + unquote(u.path)))
        if u.netloc == "ssl.bing.com":
            return self.bing(method, u, json.loads(body) if body else {})
        if u.netloc == "api.indexnow.org":
            self.announced = json.loads(body)
            return 202, None
        if u.netloc == "oauth2.googleapis.com":
            head, claims, sig = parse_qs(body.decode())["assertion"][0].split(".")
            raw = lambda x: base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))  # noqa: E731
            RSA.public_key().verify(raw(sig), f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
            assert json.loads(raw(claims))["iss"] == SA
            return 200, {"access_token": "at", "expires_in": 3600}
        assert headers["Authorization"] == "Bearer at"
        data, path = json.loads(body) if body else {}, unquote(u.path)
        if path == "/siteVerification/v1/token":
            return 200, {"method": "DNS_TXT", "token": "google-site-verification=abcdefghijklmnop"}
        if path == "/siteVerification/v1/webResource":
            if "google-site-verification=abcdefghijklmnop" not in self.txt():
                return 400, {"error": {"message": "The necessary verification token could not be found"}}
            self.owners = data.get("owners")
            return 200, {"id": "x"}
        if path == "/v1/urlInspection/index:inspect":
            ok = self.indexed or data["inspectionUrl"] != "https://example.com/"
            return 200, {"inspectionResult": {"inspectionResultLink": "https://search.google.com/search-console/inspect?x",
                                              "indexStatusResult": {"verdict": "PASS" if ok else "NEUTRAL",
                                                                    "coverageState": "Submitted and indexed" if ok else "Crawled - currently not indexed"}}}
        if path == "/webmasters/v3/sites":
            return 200, {"siteEntry": [{"siteUrl": k, "permissionLevel": v} for k, v in self.google_sites.items()]}
        if path.endswith("/searchAnalytics/query"):
            if data["dimensions"] == ["query"]:
                rows = [{"keys": [q], "clicks": c, "impressions": i, "ctr": r, "position": p} for q, c, i, r, p in self.queries]
            else:
                rows = [{"keys": [] if not data["dimensions"] else ["x"], "clicks": 8, "impressions": 126, "ctr": 0.06, "position": 13}]
            return 200, {"rows": rows}
        if path.endswith("/sitemaps"):
            return 200, {"sitemap": [{"path": "https://example.com/sitemap.xml", "errors": "2", "warnings": "0"}]}
        if method == "PUT":
            if "/sitemaps/" not in path:
                self.google_sites[path.removeprefix("/webmasters/v3/sites/")] = "siteOwner"
            return 204, None
        raise AssertionError(url)

    def bing(self, method, u, body):
        q, name = parse_qs(u.query), u.path.rsplit("/", 1)[1]
        if q["apikey"] != [BING_KEY]:
            return 400, {"ErrorCode": 3, "Message": f"ERROR!!! InvalidApiKey {q['apikey'][0]}"}
        if name == "GetUserSites":
            return 200, {"d": [{"Url": k, "IsVerified": v, "AuthenticationCode": CODE.upper(), "DnsVerificationCode": f"{CODE}.example.com"}
                               for k, v in self.bing_sites.items()]}
        if name == "AddSite":
            self.bing_sites[body["siteUrl"]] = False
        if name == "VerifySite":
            ok = any(r["fieldType"] == "CNAME" and r["subDomain"] == CODE and r["target"].rstrip(".") == "verify.bing.com"
                     for r in self.dns.records.values())
            self.bing_sites[body["siteUrl"]] = ok
            return 200, {"d": ok}
        if name == "GetQueryStats":
            now = int(time.time() * 1000)
            return 200, {"d": [{"Query": "sxnweb", "Clicks": 1, "Impressions": 3, "AvgImpressionPosition": 2, "Date": f"/Date({now}-0800)/"},
                               {"Query": "sxnweb", "Clicks": 9, "Impressions": 9, "AvgImpressionPosition": 9, "Date": f"/Date({now - 60 * 86400000})/"}]}
        if name == "GetCrawlStats":
            return 200, {"d": [{"Date": "/Date(1700000000000)/", "InIndex": 4}, {"Date": "/Date(1600000000000)/", "InIndex": 1}]}
        return 200, {"d": [] if method == "GET" else None}


@pytest.fixture
def env(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    host._commands = {"nginx -t": {"output": ""}, "systemctl reload nginx": {"output": ""}, **host._commands}
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    for app_id, domain, mode in (("site", "example.com", "managed"), ("mail", "mail.example.com", "stack"), ("job", None, "managed")):
        db.create_app(app_id, name=app_id, repo="acme/" + app_id, branch="main", installation_id=7, type="static", domain=domain, auto_deploy=0)
        db.update_app(app_id, mode=mode)
    db.update_app("site", aliases='["www.example.com"]')
    host.write_text(vhost_paths("site")[0], templates.vhost("site", "example.com", templates.proxy_body(3100, "/srv/mas/pages"), True))
    pages = {"https://example.com": html("https://example.com/", page("Site", h1="Bonjour"))}

    def fetch(url, follow=True):
        return pages.get(url.rstrip("/"), Response(url, 404, [("content-type", "text/html")], b"no"))

    ovh, config = FakeOvh(), Config(cookie_secure=False)
    save_providers(host, config, db, {"ovh": {"creds": CREDS, "account": "x"}})
    engines = Engines(ovh)
    app = create_app(host, config, db, background=False, seo_fetch=fetch, search_opener=engines, ovh_opener=ovh)
    client = TestClient(app)
    return client, app.state.seo_engine, engines, pages, db, host


def test_only_websites_are_followed(env):
    client, engine, _, pages, db, _ = env
    assert [s["key"] for s in engine.sites()] == ["site"]  # not the mail service, not the job without a domain
    pages["https://example.com"] = html("https://example.com/", page("Tool", extra='<meta name="robots" content="noindex">'))
    engine.audit("site")
    assert engine.sites()[0]["skipped"] == "private" and engine.sites()[0]["enabled"] is False
    engine.configure("site", enabled=True)
    assert engine.sites()[0]["enabled"] is True


def test_google_is_connected_and_the_site_proven_by_dns(env):
    client, engine, fake, _, db, _ = env
    h = {"X-CSRF-Token": login(client)}
    assert client.put("/api/seo/engines/google", json={"key": "{}"}, headers=h).status_code == 400
    r = client.put("/api/seo/engines/google", json={"key": KEYFILE, "owner": "me@example.org"}, headers=h)
    assert r.status_code == 200 and r.json()["email"] == SA
    assert "PRIVATE KEY" not in db.get_setting("seo_engines") and "PRIVATE" not in client.get("/api/seo").text
    assert not any("evil" in c[1] for c in fake.calls)
    r = client.post("/api/seo/sites/site/connect", json={"engine": "google"}, headers=h).json()
    assert r["state"] == "ok" and r["property"] == "sc-domain:example.com" and r["sitemap"] is None
    assert fake.txt() == ["google-site-verification=abcdefghijklmnop"] and fake.owners == [SA, "me@example.org"]
    data = engine.refresh("site")["google"]
    assert data["index"][0]["indexed"] is True and data["totals"]["clicks"] == 8
    assert client.delete("/api/seo/engines/google", headers=h).status_code == 200
    assert engine.data("site").get("google") is None and engine.site_state("site").get("google") is None


def test_a_proof_without_a_registrar_waits(env):
    client, engine, fake, _, db, _ = env
    engine.set_google(KEYFILE)
    key = engine.add_external("https://www.elsewhere.fr/")
    assert key == "ext:www.elsewhere.fr"
    r = engine.connect(key, "google")
    assert r["state"] == "pending" and r["written"] is False
    assert r["record"] == {"type": "TXT", "name": "elsewhere.fr", "value": "google-site-verification=abcdefghijklmnop"}
    assert engine.tick() is not None  # looks at the external site, the proof is too recent to ask again
    fake.dns.add("elsewhere.fr", "", "TXT", "google-site-verification=abcdefghijklmnop")  # done by the person
    assert engine.tick(time.time() + 1000) == f"google:{key}"
    assert engine.site_state(key)["google"]["state"] == "ok"
    assert engine.remove_external("www.elsewhere.fr") and not engine.site_state(key)


def test_bing_is_connected_and_read(env):
    client, engine, fake, _, _, _ = env
    with pytest.raises(SearchError) as err:
        engine.set_bing("wrongkey" * 4)
    assert "wrongkey" not in str(err.value)
    engine.set_bing(BING_KEY)
    assert engine.connect("site", "bing")["state"] == "ok"
    assert any(r["fieldType"] == "CNAME" and r["subDomain"] == CODE for r in fake.dns.records.values())
    data = engine.refresh("site")["bing"]
    assert data["totals"] == {"clicks": 1, "impressions": 3} and data["index"]["pages"] == 4


def test_positions_and_advice(env):
    client, engine, fake, _, db, _ = env
    engine.set_google(KEYFILE)
    engine.connect("site", "google")
    engine.configure("site", brand="SXNWEB", targets=["Kinesiologue Marseille", "kinésiologue marseille", "stress <b>"])
    assert engine.site_state("site")["targets"] == ["Kinesiologue Marseille", "stress b"]
    fake.indexed = False
    engine.refresh("site")
    view = engine.view("site")
    where = {p["query"]: p["google"] for p in view["positions"]}
    assert where["Kinesiologue Marseille"]["position"] == 14.2 and where["SXNWEB"]["position"] == 1.0
    assert where["stress b"]["position"] is None
    ids = [a["id"] for a in view["advice"]]
    assert ids[0] == "not-indexed" and {"target-far", "target-absent", "sitemap-errors"} <= set(ids) and "brand-unknown" not in ids


def test_a_page_that_leaves_the_index_is_told(env):
    _, engine, fake, _, _, _ = env
    told = []
    engine.tell = lambda *a: told.append(a)
    engine.set_google(KEYFILE)
    engine.connect("site", "google")
    engine.refresh("site")
    assert not told
    fake.indexed = False
    engine.refresh("site")
    engine.refresh("site")
    assert len(told) == 1 and "https://example.com/" in told[0][2]


def test_boost_writes_the_files_and_connects(env):
    client, engine, fake, pages, db, host = env
    h = {"X-CSRF-Token": login(client)}
    engine.set_google(KEYFILE)
    engine.set_bing(BING_KEY)
    db.update_app("site", resources='{"sleep_after_min": 30}')
    engine.resources.deployer.apply_resources = lambda *a: None
    r = client.post("/api/seo/sites/site/boost", headers=h).json()
    assert [(s["step"], s["ok"]) for s in r["steps"]] == [("files", True), ("awake", True), ("google", True), ("bing", True), ("look", True)]
    snippet = host.read_text("/etc/nginx/mas-maintenance/site.conf")
    assert 'if ($scheme$host = "httpswww.example.com") { return 301 https://example.com$request_uri; }' in snippet
    assert "robots.txt" in snippet and not json.loads(db.get_app("site")["resources"] or "{}")
    # the site aims at a place in search: economy mode leaves it awake
    assert engine.wants_awake(db.get_app("site"))


def test_changed_pages_are_announced_once(env):
    client, engine, fake, pages, db, host = env
    engine.set_indexnow(True)
    key = db.get_setting("seo_indexnow_key")
    assert f'location = /{key}.txt' in host.read_text("/etc/nginx/mas-maintenance/site.conf")
    engine.changed(db.get_app("site"))
    assert engine.tick(time.time() + 300) == "announce:site"
    assert fake.announced["urlList"] == ["https://example.com/"] and fake.announced["key"] == key
    assert engine.announce("site") == []
    pages["https://example.com"] = html("https://example.com/", page("Site", h1="Nouveau titre"))
    assert engine.announce("site") == ["https://example.com/"]


def test_clients_and_tokens_reach_what_they_may(env):
    client, engine, _, _, db, _ = env
    h = {"X-CSRF-Token": login(client)}
    bearer = make(db, db.get_user("admin")["id"], "write")
    anon = TestClient(client.app)
    for method, path, body in (("PUT", "/api/seo/engines/google", {"key": KEYFILE}), ("PUT", "/api/seo/engines/bing", {"key": BING_KEY}),
                               ("DELETE", "/api/seo/engines/bing", None), ("PUT", "/api/seo/engines/indexnow", {"enabled": True}),
                               ("POST", "/api/seo/external", {"domain": "x.fr"}), ("DELETE", "/api/seo/external/x.fr", None),
                               ("POST", "/api/seo/sites/site/connect", {"engine": "google"}), ("POST", "/api/seo/sites/site/boost", None)):
        assert anon.request(method, path, json=body, headers=bearer).status_code == 403, path
    assert anon.get("/api/seo/sites/site", headers=bearer).status_code == 200
    engine.set_google(KEYFILE)
    uid = db.create_user("client", auth.hash_password(PASSWORD), role="editor")
    other = TestClient(client.app)
    login(other, "client")
    assert other.get("/api/seo/sites/site").status_code == 404 and other.get("/api/seo").status_code in (401, 403)
    db.set_user_apps(uid, ["site"])
    seen = other.get("/api/seo/sites/site")
    assert seen.status_code == 200 and seen.json()["status"]["google"] is True and SA not in seen.text


def test_deleting_an_app_forgets_its_seo(env):
    _, engine, _, _, db, _ = env
    engine.configure("site", brand="X")
    db.delete_app("site")
    assert db.get_setting("seo_site:site") is None


def test_keys_are_checked():
    for bad in ("nope", "[]", '{"type": "service_account"}', json.dumps({"type": "service_account", "client_email": SA, "private_key": "x"})):
        with pytest.raises(SearchError):
            read_service_account(bad)
    with pytest.raises(SearchError):
        Bing("a key&with=stuff")
    google = Google(read_service_account(KEYFILE), lambda *a: (400, {"error": "invalid_grant", "error_description": "Invalid JWT Signature."}))
    with pytest.raises(SearchError, match="Invalid JWT"):
        google.sites()


# -- the look at the pages ------------------------------------------------------------------------------------------


def test_nginx_can_read_the_files_whatever_the_umask(env):
    """mas.service runs with UMask=0077: robots.txt and the sitemap answered 403 on every site."""
    client, engine, _, _, db, host = env
    folder = host.real("/etc/nginx/mas-site/site")
    old = os.umask(0o077)
    try:
        engine.rules.put("site", {"robots": {"enabled": True, "text": "User-agent: *"}, "sitemap": {"enabled": True, "pages": ["/"]}})
    finally:
        os.umask(old)
    assert folder.stat().st_mode & 0o777 == 0o755 and folder.parent.stat().st_mode & 0o777 == 0o755
    folder.chmod(0o700)  # written by an earlier version
    engine.rules.heal()
    assert folder.stat().st_mode & 0o777 == 0o755


def test_audit_reads_the_sitemap_robots_names(env):
    pages = {"https://a.fr/": html("https://a.fr/", page("A")),
             "https://a.fr/robots.txt": html("https://a.fr/robots.txt", "User-agent: *\nSitemap: https://a.fr/sitemap-index.xml", ctype="text/plain"),
             "https://a.fr/sitemap-index.xml": html("x", "<sitemapindex><sitemap><loc>https://a.fr/s0.xml</loc></sitemap></sitemapindex>"),
             "https://a.fr/s0.xml": html("x", "<urlset><url><loc>https://a.fr/</loc></url><url><loc>https://a.fr/b?x=1&amp;y=2</loc></url><url><loc>http://127.0.0.1:5432/</loc></url></urlset>"),
             "https://www.a.fr/": html("https://www.a.fr/", page("A"))}
    fetch = lambda url, follow=True: pages.get(url, Response(url, 404, [], b""))  # noqa: E731
    r = seo.audit("a.fr", fetch)
    ids = {i["id"] for i in r["site"]}
    assert r["sitemap_url"] == "https://a.fr/sitemap-index.xml" and "sitemap-missing" not in ids and "www-duplicate" in ids
    assert r["urls"] == ["https://a.fr/", "https://a.fr/b?x=1&y=2"]
    assert [i["level"] for i in r["site"] if i["id"] == "sitemap-foreign"] == ["info"]
    pages["https://a.fr/s0.xml"] = html("x", "<urlset><url><loc>http://localhost:3000</loc></url><url><loc>http://localhost:3000/b</loc></url></urlset>")
    r = seo.audit("a.fr", fetch)
    found = [i for i in r["site"] if i["id"] == "sitemap-foreign"]
    assert found[0]["level"] == "error" and "localhost:3000" in str(found[0]) and r["urls"] == ["https://a.fr/"]
    cfg = {"robots": {"enabled": False}, "sitemap": {"enabled": False}}
    assert {"robots", "sitemap"} <= set(siterules.needed(cfg, r, "a.fr", []))
    pages["https://a.fr/robots.txt"] = html("x", "Forbidden", 403)
    pages["https://a.fr/sitemap.xml"] = html("x", "Forbidden", 403)
    assert {"robots-forbidden", "sitemap-forbidden"} <= {i["id"] for i in seo.audit("a.fr", fetch)["site"]}


def test_brand_and_targets_on_the_home_page():
    ld = '<script type="application/ld+json">{"@graph": [{"@type": "WebSite", "name": "SXN Web", "alternateName": ["SXNWEB"]}]}</script>'
    ids = lambda body, *a: {i["id"] for i in seo.check_home(seo.read(body), *a)}  # noqa: E731
    assert "brand-spelling" in ids(page("SXN Web, sites"), [], "SXNWEB")
    assert ids(page("SXN Web, sites", extra=ld), [], "SXNWEB") == {"brand-text"}
    assert "target-missing" in ids(page("Baptiste"), ["kinésiologue Marseille"], "")
    assert "target-weak" in ids(page("Kinesiologue à Marseille"), ["kinésiologue Marseille"], "")
    assert not {"target-missing", "target-weak"} & ids(page("Kinésiologue à Marseille", h1="Kinésiologues à Marseille"), ["kinésiologue Marseille"], "")


def test_one_host_only_redirects_its_twin():
    out = nginx_rules("a", {"redirects": [], "robots": {"enabled": False}, "sitemap": {"enabled": False}, "one_host": True},
                      "a.fr", ["www.a.fr", "shop.a.fr", 'x"; evil'])
    assert "httpswww.a.fr" in out and "shop" not in out and "evil" not in out
