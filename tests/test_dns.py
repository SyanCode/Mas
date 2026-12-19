"""OVH DNS integration: signed client, record logic, API, wait for DNS before certbot."""

from __future__ import annotations

import hashlib
import json
from urllib.parse import parse_qs, unquote, urlparse

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.dns import IPV4_KEY, load_providers, save_providers
from mas.dnsproviders import CloudflareProvider, DnsConflict, DnsError, OvhProvider, point_domain
from mas.host import FixtureHost
from mas.ovh import OvhError, signature, token_url, validate_ip

IP = "93.184.216.34"
CREDS = {"endpoint": "ovh-eu", "application_key": "AK", "application_secret": "AS-secret",
         "consumer_key": "CK-secret"}


class FakeOvh:
    """Just enough of api.ovh.com for /me, zones and records."""

    def __init__(self):
        self.zones = ["example.com", "sxn.fr"]
        self.records: dict[int, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.next_id = 1

    def add(self, zone, sub, ftype, target):
        rid = self.next_id
        self.next_id += 1
        self.records[rid] = {"id": rid, "zone": zone, "subDomain": sub, "fieldType": ftype, "target": target}
        return rid

    def __call__(self, method, url, headers, body):
        parsed = urlparse(url)
        path = parsed.path.removeprefix("/1.0")
        self.calls.append((method, path))
        if path == "/auth/time":
            return 200, 1_700_000_000
        assert headers["X-Ovh-Signature"].startswith("$1$")
        assert headers["X-Ovh-Consumer"] == "CK-secret"
        if path == "/me":
            return 200, {"nichandle": "ab12345-ovh", "firstname": "Syan", "name": None}
        if path == "/domain/zone":
            return 200, self.zones
        parts = path.split("/")  # ['', 'domain', 'zone', zone, 'record', id?]
        zone = parts[3]
        if zone not in self.zones:
            return 404, {"message": "This service does not exist"}
        if parts[4:] == ["refresh"]:
            return 200, None
        if parts[4:] == ["record"] and method == "GET":
            q = parse_qs(parsed.query, keep_blank_values=True)
            return 200, [r["id"] for r in self.records.values() if r["zone"] == zone
                         and r["fieldType"] == q["fieldType"][0] and r["subDomain"] == q["subDomain"][0]]
        if parts[4:] == ["record"] and method == "POST":
            data = json.loads(body)
            return 200, self.records[self.add(zone, data["subDomain"], data["fieldType"], data["target"])]
        rid = int(parts[5])
        if method == "GET":
            return 200, self.records[rid]
        if method == "PUT":
            self.records[rid]["target"] = json.loads(body)["target"]
            return 200, None
        return 400, {"message": f"unexpected {method} {path}"}


def test_signature_and_token_url():
    sig = signature("AS", "CK", "GET", "https://eu.api.ovh.com/1.0/me", "", 1_700_000_000)
    assert sig == "$1$" + hashlib.sha1(b"AS+CK+GET+https://eu.api.ovh.com/1.0/me++1700000000").hexdigest()
    url = token_url("ovh-eu")
    assert url.startswith("https://eu.api.ovh.com/createToken/?GET=/me")
    assert "DELETE" not in url


def test_point_domain_creates_and_is_idempotent():
    fake = FakeOvh()
    client = OvhProvider(CREDS, fake)
    result = point_domain(client, "example.com", "Test", IP, "2001:db8::1")
    assert result["domain"] == "test.example.com"
    assert {(r["fieldType"], r["subDomain"], r["target"]) for r in fake.records.values()} == {
        ("A", "test", IP), ("AAAA", "test", "2001:db8::1")}
    assert ("POST", "/domain/zone/example.com/refresh") in fake.calls

    fake.calls.clear()
    again = point_domain(client, "example.com", "test", IP, "2001:db8::1")
    assert all("already set" in c for c in again["changes"])
    assert ("POST", "/domain/zone/example.com/refresh") not in fake.calls


def test_point_domain_conflicts():
    fake = FakeOvh()
    client = OvhProvider(CREDS, fake)
    rid = fake.add("example.com", "shop", "A", "1.2.3.4")
    with pytest.raises(DnsConflict) as exc:
        point_domain(client, "example.com", "shop", IP)
    assert exc.value.kind == "points-elsewhere" and "1.2.3.4" in str(exc.value)
    point_domain(client, "example.com", "shop", IP, overwrite=True)
    assert fake.records[rid]["target"] == IP and len(fake.records) == 1

    fake.add("example.com", "www", "CNAME", "example.com.")
    with pytest.raises(DnsConflict) as exc:
        point_domain(client, "example.com", "www", IP, overwrite=True)
    assert exc.value.kind == "cname"

    with pytest.raises(DnsError):
        point_domain(client, "not-mine.com", "x", IP)
    with pytest.raises(DnsError):
        point_domain(client, "example.com", "bad_label!", IP)


def test_validate_ip():
    assert validate_ip(IP, 4) == IP
    for bad, version in [("192.168.1.10", 4), ("2001:db8::1", 4), ("nope", 4), ("127.0.0.1", 4)]:
        with pytest.raises(OvhError):
            validate_ip(bad, version)


def test_credentials_are_encrypted_at_rest(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    config = Config(secret_key_path="/etc/mas/secret.key")
    save_providers(host, config, db, {"ovh": {"creds": CREDS, "account": "ab12345-ovh"}})
    raw = db.get_setting("dns_providers")
    assert "AS-secret" not in raw and "CK-secret" not in raw
    assert load_providers(host, config, db)["ovh"]["creds"] == CREDS


def test_legacy_ovh_setting_is_migrated(tmp_path):
    from mas.envcrypt import encrypt_env, load_fernet

    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    config = Config(secret_key_path="/etc/mas/secret.key")
    db.set_setting("ovh_credentials", encrypt_env(load_fernet(host, config.secret_key_path), CREDS))
    db.set_setting("ovh_account", json.dumps({"nichandle": "ab12345-ovh"}))
    assert load_providers(host, config, db) == {"ovh": {"creds": CREDS, "account": "ab12345-ovh"}}
    assert db.get_setting("ovh_credentials") is None and db.get_setting("dns_providers")


# -- API -----------------------------------------------------------------------------


@pytest.fixture
def api(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    host._commands["*"] = {"returncode": 0}
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password("correct horse battery"))
    fake = FakeOvh()
    app = create_app(host, Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key"), db,
                     background=False, ovh_opener=fake)
    queued: list = []
    app.state.deployer.enqueue = lambda app_id, trigger, actor, sha=None, rollback_to=None: \
        queued.append((app_id, trigger)) or 7
    client = TestClient(app)
    csrf = client.post("/api/login", json={"username": "admin", "password": "correct horse battery"}).json()["csrf"]
    db.create_app("web", name="web", repo="acme/web", branch="main", type="nextjs", port=7100)
    return client, db, fake, queued, {"X-CSRF-Token": csrf}


def connect(client, h):
    return client.post("/api/dns/providers", json={"type": "ovh", "credentials": CREDS}, headers=h)


def test_connect_and_settings(api):
    client, db, fake, queued, h = api
    r = connect(client, h)
    assert r.status_code == 200 and r.json()["zones"] == ["example.com", "sxn.fr"]
    status = client.get("/api/dns/status").json()
    assert status["providers"] == [{"type": "ovh", "label": "OVHcloud", "account": "ab12345-ovh"}]
    assert {p["type"] for p in status["catalog"]} >= {"ovh", "cloudflare", "gandi", "hetzner", "digitalocean",
                                                      "porkbun"}
    assert client.put("/api/dns/settings", json={"ipv4": "192.168.1.10"}, headers=h).status_code == 400
    assert client.put("/api/dns/settings", json={"ipv4": IP}, headers=h).json()["ipv4"] == IP
    assert [z["zone"] for z in client.get("/api/dns/zones").json()] == ["example.com", "sxn.fr"]
    assert client.get("/api/dns/check?zone=../../me&subdomain=x").status_code == 400
    assert client.get("/api/dns/check?zone=other.com&subdomain=x").status_code == 404


def test_link_domain_creates_record_and_redeploys(api):
    client, db, fake, queued, h = api
    connect(client, h)
    body = {"zone": "example.com", "subdomain": "web"}
    assert "IPv4" in client.post("/api/apps/web/domain", json=body, headers=h).json()["detail"]
    db.set_setting(IPV4_KEY, IP)

    check = client.get("/api/dns/check?zone=example.com&subdomain=web").json()
    assert check["domain"] == "web.example.com" and not check["records"] and not check["used_by"]

    r = client.post("/api/apps/web/domain", json=body, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["domain"] == "web.example.com" and r.json()["release_id"] == 7
    assert db.get_app("web")["domain"] == "web.example.com"
    assert queued == [("web", "manual")]
    assert any(rec["target"] == IP and rec["subDomain"] == "web" for rec in fake.records.values())
    assert client.get("/api/dns/check?zone=example.com&subdomain=web").json()["points_here"]


def test_link_domain_refusals(api):
    client, db, fake, queued, h = api
    connect(client, h)
    db.set_setting(IPV4_KEY, IP)
    fake.add("example.com", "taken", "A", "9.9.9.9")
    r = client.post("/api/apps/web/domain", json={"zone": "example.com", "subdomain": "taken"}, headers=h)
    assert r.status_code == 409 and r.json()["detail"].startswith("points-elsewhere:")
    assert db.get_app("web")["domain"] is None and queued == []
    r = client.post("/api/apps/web/domain", json={"zone": "example.com", "subdomain": "taken", "overwrite": True},
                    headers=h)
    assert r.status_code == 200

    # already served by a vhost of the fixture server
    r = client.post("/api/apps/web/domain", json={"domain": "blog.example.com"}, headers=h)
    assert r.status_code == 409 and "already served" in r.json()["detail"]

    db.create_app("legacy", name="l", repo="acme/l", branch="main", type="php", mode="adopted")
    r = client.post("/api/apps/legacy/domain", json={"domain": "x.example.com"}, headers=h)
    assert r.status_code == 400


def test_deploy_waits_for_dns_before_certbot(tmp_path, monkeypatch):
    from mas.deploy import Deployer, ReleaseLog

    monkeypatch.setattr("mas.deploy.time.sleep", lambda s: None)
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.set_setting(IPV4_KEY, IP)
    answers = [[], ["1.1.1.1"], [IP]]
    deployer = Deployer(host, Config(dns_wait_seconds=30), db, lambda: None, resolver=lambda name: answers.pop(0))
    log = ReleaseLog(tmp_path / "x.log")
    deployer._wait_dns("web.example.com", log)
    log.close()
    assert f"DNS: web.example.com → {IP}" in (tmp_path / "x.log").read_text(encoding="utf-8")
    assert answers == []


class FakeCloudflare:
    def __init__(self):
        self.records = []

    def __call__(self, method, url, headers, body):
        assert headers["Authorization"] == "Bearer cf-token"
        parsed = urlparse(url)
        path, q = parsed.path.removeprefix("/client/v4"), parse_qs(parsed.query)
        if path == "/user/tokens/verify":
            return 200, {"success": True, "result": {"status": "active"}}
        if path == "/zones":
            return 200, {"success": True, "result": [{"id": "z1", "name": "example.org"}],
                         "result_info": {"total_pages": 1}}
        if path == "/zones/z1/dns_records" and method == "GET":
            return 200, {"success": True, "result": [r for r in self.records
                                                     if r["type"] == q["type"][0] and r["name"] == q["name"][0]]}
        if path == "/zones/z1/dns_records" and method == "POST":
            data = json.loads(body)
            assert data["proxied"] is False
            self.records.append({"id": f"r{len(self.records)}", **data})
            return 200, {"success": True, "result": self.records[-1]}
        return 404, {"success": False, "errors": [{"message": "not found"}]}


def test_cloudflare_point_domain():
    fake = FakeCloudflare()
    cf = CloudflareProvider({"api_token": "cf-token"}, fake)
    assert cf.verify() == "API token" and cf.zones() == ["example.org"]
    result = point_domain(cf, "example.org", "app", IP)
    assert result["provider"] == "Cloudflare" and result["domain"] == "app.example.org"
    assert fake.records[0]["name"] == "app.example.org" and fake.records[0]["content"] == IP
    assert all("already set" in c for c in point_domain(cf, "example.org", "app", IP)["changes"])


# -- root domains and their www ------------------------------------------------------------


def test_root_domains():
    from mas.domains import is_root, record_name, www_of
    assert is_root("klarfi.com") and is_root("shop.co.uk")
    assert not is_root("app.klarfi.com") and not is_root("www.klarfi.com") and not is_root("a.shop.co.uk")
    assert www_of("Klarfi.com") == "www.klarfi.com" and www_of("app.klarfi.com") is None and www_of(None) is None
    assert record_name("klarfi.com") == "@" and record_name("app.klarfi.com") == "app"
    assert record_name("a.b.shop.co.uk") == "a.b"


def test_root_domain_brings_its_www(api):
    client, db, fake, queued, h = api
    connect(client, h)
    db.set_setting(IPV4_KEY, IP)
    r = client.post("/api/apps/web/domain", json={"zone": "sxn.fr", "subdomain": ""}, headers=h)
    assert r.status_code == 200, r.text
    assert any(c.startswith("www: A ") for c in r.json()["changes"])
    assert {(rec["subDomain"], rec["target"]) for rec in fake.records.values()} >= {("", IP), ("www", IP)}
    assert json.loads(db.get_app("web")["aliases"]) == ["www.sxn.fr"]

    # a sub-domain has no www; the www of the previous root domain goes with it
    r = client.post("/api/apps/web/domain", json={"zone": "example.com", "subdomain": "web"}, headers=h)
    assert not any(c.startswith("www") for c in r.json()["changes"])
    assert db.get_app("web")["aliases"] is None


def test_www_pointing_elsewhere_is_not_changed(api):
    client, db, fake, queued, h = api
    connect(client, h)
    db.set_setting(IPV4_KEY, IP)
    fake.add("example.com", "www", "A", "9.9.9.9")
    r = client.post("/api/apps/web/domain", json={"zone": "example.com", "subdomain": ""}, headers=h)
    assert r.status_code == 200
    assert any("www: " in c and "not changed" in c for c in r.json()["changes"])
    assert any(rec["subDomain"] == "www" and rec["target"] == "9.9.9.9" for rec in fake.records.values())


def test_www_alias_on_create_and_patch_and_domain_check(api):
    client, db, fake, queued, h = api
    db.set_setting(IPV4_KEY, IP)
    db.create_app("other", name="o", repo="acme/o", branch="main", type="static", domain="www.taken.com")
    body = {"id": "site", "repo": "acme/site", "branch": "main", "installation_id": 1, "type": "static",
            "domain": "klarfi.com"}
    assert client.post("/api/apps", json=body, headers=h).json()["aliases"] == ["www.klarfi.com"]
    taken = {**body, "id": "taken", "domain": "taken.com"}
    assert client.post("/api/apps", json=taken, headers=h).json()["aliases"] == []  # its www is another app
    assert client.patch("/api/apps/site", json={"domain": "app.klarfi.com"}, headers=h).json()["aliases"] == []
    assert client.patch("/api/apps/site", json={"domain": "klarfi.fr"}, headers=h).json()["aliases"] == \
        ["www.klarfi.fr"]

    client.app.state.deployer.resolver = lambda name: {"klarfi.fr": [IP], "www.klarfi.fr": []}.get(name, ["9.9.9.9"])
    checks = {c["name"]: c for c in client.get("/api/apps/site/domains").json()["domains"]}
    assert checks["klarfi.fr"]["status"] == "ok"
    assert checks["www.klarfi.fr"]["status"] == "missing"
    assert checks["www.klarfi.fr"]["records"][0] == {"type": "CNAME", "name": "www", "value": "klarfi.fr."}
    client.patch("/api/apps/site", json={"domain": "shop.klarfi.fr"}, headers=h)
    checks = client.get("/api/apps/site/domains").json()["domains"]
    assert checks == [{"name": "shop.klarfi.fr", "status": "elsewhere", "ips": ["9.9.9.9"],
                       "records": [{"type": "A", "name": "shop", "value": IP}]}]


# -- records with no app (set_record) ----------------------------------------------------------


def test_set_record_a_cname_and_conflicts():
    from mas.dnsproviders import set_record
    fake = FakeOvh()
    ovh = OvhProvider(CREDS, fake)
    r = set_record(ovh, "example.com", "srv", "a", IP)
    assert r == {"domain": "srv.example.com", "type": "A", "changes": [f"A {IP} (created)"], "provider": "OVHcloud"}
    assert ("POST", "/domain/zone/example.com/refresh") in fake.calls
    fake.calls.clear()
    assert "already set" in set_record(ovh, "example.com", "srv", "A", IP)["changes"][0]
    assert ("POST", "/domain/zone/example.com/refresh") not in fake.calls

    with pytest.raises(DnsConflict) as exc:
        set_record(ovh, "example.com", "srv", "A", "1.2.3.4")
    assert exc.value.kind == "points-elsewhere"
    set_record(ovh, "example.com", "srv", "A", "1.2.3.4", overwrite=True)
    assert [x["target"] for x in fake.records.values()] == ["1.2.3.4"]

    # a CNAME never shares its name, in either direction
    with pytest.raises(DnsConflict) as exc:
        set_record(ovh, "example.com", "srv", "CNAME", "other.net", overwrite=True)
    assert exc.value.kind == "occupied"
    set_record(ovh, "example.com", "blog", "CNAME", "Hosting.Example.net")
    assert fake.records[max(fake.records)]["target"] == "hosting.example.net."
    assert "already set" in set_record(ovh, "example.com", "blog", "CNAME", "hosting.example.net.")["changes"][0]
    with pytest.raises(DnsConflict) as exc:
        set_record(ovh, "example.com", "blog", "TXT", "hello", overwrite=True)
    assert exc.value.kind == "cname"


def test_set_record_txt_lives_beside_others():
    from mas.dnsproviders import set_record
    fake = FakeOvh()
    ovh = OvhProvider(CREDS, fake)
    fake.add("sxn.fr", "", "TXT", '"google-site-verification=abc"')  # OVH returns TXT values quoted
    fake.add("sxn.fr", "", "TXT", '"v=spf1 mx -all"')

    assert "already set" in set_record(ovh, "sxn.fr", "", "TXT", "v=spf1 mx -all")["changes"][0]
    set_record(ovh, "sxn.fr", "", "TXT", "google-site-verification=xyz")  # added, the first one stays
    assert len([x for x in fake.records.values() if x["fieldType"] == "TXT"]) == 3
    with pytest.raises(DnsConflict) as exc:  # one SPF per name
        set_record(ovh, "sxn.fr", "", "TXT", "v=spf1 a mx -all")
    assert "v=spf1 mx -all" in str(exc.value)
    set_record(ovh, "sxn.fr", "", "TXT", "v=spf1 a mx -all", overwrite=True)
    targets = {x["target"] for x in fake.records.values()}
    assert "v=spf1 a mx -all" in targets and '"v=spf1 mx -all"' not in targets
    assert '"google-site-verification=abc"' in targets

    dkim = "v=DKIM1; k=rsa; p=" + "A" * 400  # longer than one 255-byte string
    assert set_record(ovh, "sxn.fr", "mail._domainkey", "TXT", dkim)["domain"] == "mail._domainkey.sxn.fr"
    assert ovh.records("sxn.fr", "mail._domainkey", ("TXT",))[0]["target"] == dkim


def test_set_record_refuses_bad_input():
    from mas.dnsproviders import _clean, _quote_txt, set_record
    ovh = OvhProvider(CREDS, FakeOvh())
    for rtype, target in [("A", "192.168.1.2"), ("A", "2001:db8::1"), ("AAAA", IP), ("CNAME", "not a host"),
                          ("TXT", ""), ("TXT", 'say "hi"'), ("TXT", "two\nlines"), ("MX", "10 mail.sxn.fr."),
                          ("TXT", "x" * 5000)]:
        with pytest.raises(DnsError) as exc:
            set_record(ovh, "sxn.fr", "x", rtype, target)
        assert not isinstance(exc.value, DnsConflict)
    with pytest.raises(DnsError):
        set_record(ovh, "not-mine.com", "x", "A", IP)
    with pytest.raises(DnsError):
        set_record(ovh, "sxn.fr", "bad_label!", "A", IP)
    long = "p=" + "B" * 300
    assert _quote_txt(long).count('"') == 4 and _clean("TXT", _quote_txt(long)) == long
    assert _clean("A", '"1.2.3.4"') == '"1.2.3.4"'


def test_record_api_without_an_app(api):
    client, db, fake, queued, h = api
    connect(client, h)
    body = {"zone": "sxn.fr", "subdomain": "srv", "type": "A"}
    assert "IPv4" in client.post("/api/dns/record", json=body, headers=h).json()["detail"]
    db.set_setting(IPV4_KEY, IP)

    r = client.post("/api/dns/record", json=body, headers=h)  # no target: this server's IP
    assert r.status_code == 200, r.text
    assert r.json()["changes"] == [f"A {IP} (created)"]
    assert "IPv6" in client.post("/api/dns/record", json={**body, "type": "AAAA"}, headers=h).json()["detail"]
    assert client.post("/api/dns/record", json={**body, "target": "10.0.0.1"}, headers=h).status_code == 400
    assert client.post("/api/dns/record", json={**body, "type": "MX", "target": "x"}, headers=h).status_code == 400
    assert client.post("/api/dns/record", json={**body, "zone": "other.com"}, headers=h).status_code == 404
    r = client.post("/api/dns/record", json={**body, "target": "1.2.3.4"}, headers=h)
    assert r.status_code == 409 and "points-elsewhere" in r.json()["detail"]
    txt = {"zone": "sxn.fr", "subdomain": "", "type": "TXT", "target": "v=spf1 mx -all"}
    assert client.post("/api/dns/record", json=txt, headers=h).status_code == 200

    listed = client.get("/api/dns/records?zone=sxn.fr&subdomain=srv").json()
    assert listed == {"domain": "srv.sxn.fr", "provider": "OVHcloud", "records": [{"type": "A", "target": IP}]}
    root = client.get("/api/dns/records?zone=sxn.fr").json()
    assert root["records"] == [{"type": "TXT", "target": "v=spf1 mx -all"}]
    assert client.get("/api/dns/records?zone=sxn.fr&subdomain=bad_one!").status_code == 400
    dmarc = {"zone": "sxn.fr", "subdomain": "_dmarc", "type": "TXT", "target": "v=DMARC1; p=quarantine"}
    assert client.post("/api/dns/record", json=dmarc, headers=h).status_code == 200
    assert db.get_app("web")["domain"] in (None, "")  # no app touched
    assert not queued


def test_gandi_txt_joins_the_set():
    from mas.dnsproviders import GandiProvider, set_record
    sets: dict[tuple[str, str], list[str]] = {("@", "TXT"): ['"google-site-verification=abc"']}

    def fake(method, url, headers, body):
        path = urlparse(url).path.removeprefix("/v5/livedns")
        if path == "/domains":
            return 200, [{"fqdn": "sxn.fr"}]
        if path == "/domains/sxn.fr/records" and method == "POST":
            data = json.loads(body)
            sets[(data["rrset_name"], data["rrset_type"])] = data["rrset_values"]
            return 201, {}
        _, _, _, name, rtype = unquote(path).strip("/").split("/")
        if method == "GET":
            return (200, {"rrset_values": sets[(name, rtype)]}) if (name, rtype) in sets else (404, {})
        sets[(name, rtype)] = json.loads(body)["rrset_values"]
        return 201, {}

    gandi = GandiProvider({"token": "t"}, fake)
    set_record(gandi, "sxn.fr", "", "TXT", "v=spf1 mx -all")
    assert sets[("@", "TXT")] == ["google-site-verification=abc", "v=spf1 mx -all"]
    set_record(gandi, "sxn.fr", "", "TXT", "v=spf1 a mx -all", overwrite=True)
    assert sets[("@", "TXT")] == ["google-site-verification=abc", "v=spf1 a mx -all"]
    set_record(gandi, "sxn.fr", "srv", "A", IP)
    assert sets[("srv", "A")] == [IP]


def test_tokens_add_records_but_never_replace_them(api):
    client, db, fake, queued, h = api
    connect(client, h)
    db.set_setting(IPV4_KEY, IP)
    token = auth.new_api_token()
    db.create_api_token("ci", auth.hash_token(token), db.get_user("admin")["id"], "write", None)
    th = {"Authorization": f"Bearer {token}"}
    client.cookies.clear()  # the token alone
    body = {"zone": "sxn.fr", "subdomain": "srv", "type": "A"}
    assert client.post("/api/dns/record", json={**body, "overwrite": True}, headers=th).status_code == 403
    acme = {"zone": "sxn.fr", "subdomain": "_acme-challenge", "type": "TXT", "target": "x" * 43}
    assert client.post("/api/dns/record", json=acme, headers=th).status_code == 403
    # a wildcard covers _acme-challenge: its CNAME target would get certificates for the whole zone
    for sub in ("*", "*.www", "_acme-challenge.www"):
        wild = {"zone": "sxn.fr", "subdomain": sub, "type": "CNAME", "target": "attacker.example.net"}
        assert client.post("/api/dns/record", json=wild, headers=th).status_code in (400, 403)
    star = {"zone": "sxn.fr", "subdomain": "*", "type": "CNAME", "target": "attacker.example.net"}
    assert client.post("/api/dns/record", json=star, headers=th).status_code == 403
    # a CNAME to any host gives the name to that host's owner; DKIM / DMARC decide who sends mail as the domain
    out = {"zone": "sxn.fr", "subdomain": "login", "type": "CNAME", "target": "attacker.example.net"}
    assert client.post("/api/dns/record", json=out, headers=th).status_code == 403
    for sub, value in (("x._domainkey", "v=DKIM1; k=rsa; p=MIIBIjANBgkq"), ("_dmarc", "v=DMARC1; p=none"),
                       ("_mta-sts", "v=STSv1; id=1"), ("_smtp._tls", "v=TLSRPTv1; rua=mailto:a@evil.example")):
        txt = {"zone": "sxn.fr", "subdomain": sub, "type": "TXT", "target": value}
        assert client.post("/api/dns/record", json=txt, headers=th).status_code == 403, sub
    inside = {"zone": "sxn.fr", "subdomain": "docs", "type": "CNAME", "target": "www.sxn.fr"}
    assert client.post("/api/dns/record", json=inside, headers=th).status_code == 200  # a name of the zone itself
    r = client.post("/api/dns/record", json=body, headers=th)
    assert r.status_code == 200, r.text  # a new record is fine
    r = client.post("/api/apps/web/domain", json={"zone": "sxn.fr", "subdomain": "shop", "overwrite": True}, headers=th)
    assert r.status_code == 403 and db.get_app("web")["domain"] in (None, "")


def test_tokens_never_take_over_a_name_that_has_records(api):
    client, db, fake, queued, h = api
    connect(client, h)
    db.set_setting(IPV4_KEY, IP)
    fake.add("sxn.fr", "mail", "A", "8.8.4.4")  # the mail server, hosted elsewhere
    fake.add("sxn.fr", "", "A", "8.8.4.4")
    token = auth.new_api_token()
    db.create_api_token("ci", auth.hash_token(token), db.get_user("admin")["id"], "write", None)
    th = {"Authorization": f"Bearer {token}"}
    client.cookies.clear()
    before = {k: dict(v) for k, v in fake.records.items()}
    # replacing it through the records route of an app domain
    r = client.post("/api/dns/records", json={"zone": "sxn.fr", "subdomain": "mail", "overwrite": True}, headers=th)
    assert r.status_code == 403
    r = client.post("/api/dns/records", json={"zone": "sxn.fr", "subdomain": "mail"}, headers=th)
    assert r.status_code == 403 and "already has A" in r.json()["detail"]
    # an AAAA beside the A (IPv6 visitors and a certificate check over IPv6 would go there), a TXT proof
    for body in ({"type": "AAAA", "target": "2a00:1450:4007::66"}, {"type": "TXT", "target": "google-site-verification=x"}):
        r = client.post("/api/dns/record", json={"zone": "sxn.fr", "subdomain": "mail", **body}, headers=th)
        assert r.status_code == 403, (body, r.text)
    r = client.post("/api/dns/record", json={"zone": "sxn.fr", "subdomain": "", "type": "TXT", "target": "v=spf1 -all"},
                    headers=th)
    assert r.status_code == 403
    # a new name, but pointed at someone else's server
    r = client.post("/api/dns/record", json={"zone": "sxn.fr", "subdomain": "new", "type": "A", "target": "8.8.8.8"},
                    headers=th)
    assert r.status_code == 403 and "this server" in r.json()["detail"]
    assert fake.records == before
    # a new name pointed here: fine; a DKIM key, even on its own name, is a person's choice (mas dns set)
    assert client.post("/api/dns/record", json={"zone": "sxn.fr", "subdomain": "new", "type": "A"}, headers=th).status_code == 200
    dkim = {"zone": "sxn.fr", "subdomain": "mail._domainkey", "type": "TXT", "target": "v=DKIM1; k=rsa; p=MIIB"}
    assert client.post("/api/dns/record", json=dkim, headers=th).status_code == 403


def test_a_wildcard_certificate_from_the_dashboard(api, monkeypatch):
    import threading
    client, db, fake, queued, h = api
    connect(client, h)
    release, calls = threading.Event(), []

    def issue(host, config, domain):
        calls.append(domain)
        release.wait(10)
        return (domain == "example.com", "certbot: refused")
    monkeypatch.setattr("mas.acmedns.issue", issue)

    assert client.post("/api/dns/wildcard", json={"domain": "other.net"}, headers=h).status_code == 404
    assert client.post("/api/dns/wildcard", json={"domain": "bad domain"}, headers=h).status_code == 400
    r = client.post("/api/dns/wildcard", json={"domain": "*.Example.com"}, headers=h)
    assert r.status_code == 200 and r.json()["domain"] == "example.com"
    # a second request while certbot runs would race on the same TXT records
    assert client.post("/api/dns/wildcard", json={"domain": "example.com"}, headers=h).status_code == 409
    assert client.get("/api/dns/wildcard").json()["jobs"]["example.com"]["state"] == "running"
    release.set()
    for _ in range(100):
        if client.get("/api/dns/wildcard").json()["jobs"]["example.com"]["state"] != "running":
            break
        threading.Event().wait(0.05)
    assert client.get("/api/dns/wildcard").json()["jobs"]["example.com"]["state"] == "ok"
    assert calls == ["example.com"]
    client.post("/api/dns/wildcard", json={"domain": "sxn.fr"}, headers=h)
    for _ in range(100):
        job = client.get("/api/dns/wildcard").json()["jobs"].get("sxn.fr", {})
        if job.get("state") not in (None, "running"):
            break
        threading.Event().wait(0.05)
    assert job == {"state": "failed", "detail": "certbot: refused", "at": job["at"]}
    assert not auth.api_token_allowed("/api/dns/wildcard")  # certbot as root, records for a whole domain


def test_a_wildcard_request_cut_by_a_restart_says_so(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password("correct horse battery"))
    db.set_setting("certwild:jobs", json.dumps({"example.com": {"state": "running", "detail": "", "at": 1},
                                                "sxn.fr": {"state": "ok", "detail": "", "at": 2}}))
    app = create_app(host, Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key"), db,
                     background=False, ovh_opener=FakeOvh())
    client = TestClient(app)
    client.post("/api/login", json={"username": "admin", "password": "correct horse battery"})
    jobs = client.get("/api/dns/wildcard").json()["jobs"]
    assert jobs["example.com"]["state"] == "failed" and "restarted" in jobs["example.com"]["detail"]
    assert jobs["sxn.fr"]["state"] == "ok"


def test_tokens_see_every_kind_of_record_and_stay_off_zones_when_limited(api):
    client, db, fake, queued, h = api
    connect(client, h)
    db.set_setting(IPV4_KEY, IP)
    fake.add("sxn.fr", "mx", "MX", "10 mail.example.net.")  # a name in use by its MX alone
    fake.add("sxn.fr", "www", "AAAA", "2a00:1450:4007::66")  # the www of the apex, served elsewhere over IPv6
    token = auth.new_api_token()
    db.create_api_token("ci", auth.hash_token(token), db.get_user("admin")["id"], "write", None)
    th = {"Authorization": f"Bearer {token}"}
    client.cookies.clear()
    r = client.post("/api/dns/record", json={"zone": "sxn.fr", "subdomain": "mx", "type": "A"}, headers=th)
    assert r.status_code == 403 and "MX" in r.json()["detail"]
    r = client.post("/api/apps/web/domain", json={"zone": "sxn.fr", "subdomain": ""}, headers=th)
    assert r.status_code == 200, r.text
    www = [r["fieldType"] for r in fake.records.values() if r["zone"] == "sxn.fr" and r["subDomain"] == "www"]
    assert www == ["AAAA"]  # no A added beside it
    # a token limited to one app writes no record on the registrar's zones
    limited = auth.new_api_token()
    db.create_api_token("one", auth.hash_token(limited), db.get_user("admin")["id"], "write", None, apps=["web"])
    r = client.post("/api/apps/web/domain", json={"zone": "sxn.fr", "subdomain": "other"},
                    headers={"Authorization": f"Bearer {limited}"})
    assert r.status_code == 403 and "limited" in r.json()["detail"]


def test_a_person_writes_mail_records_from_the_server(tmp_path, monkeypatch):
    """What API tokens never write (DKIM, DMARC) is written by root with `mas dns set`."""
    from typer.testing import CliRunner
    from mas import cli, dns as dns_mod
    from tests.fixtures import server

    class Stub:
        label = "Stub"
        made: list = []

        def zones(self):
            return ["sxn.fr"]

        def records(self, zone, sub, types):
            return []

        def create(self, zone, sub, rtype, target):
            self.made.append((sub, rtype, target))

        def commit(self, zone):
            pass

    monkeypatch.setattr(dns_mod, "zone_index", lambda *a, **k: ({"sxn.fr": Stub()}, []))
    root = server.build(tmp_path / "srv")
    base = ["--fixture", str(root), "--db", str(tmp_path / "mas.db"), "dns", "set"]
    out = CliRunner().invoke(cli.app, [*base, "sxn.fr", "mail._domainkey", "TXT", "v=DKIM1; k=rsa; p=MIIB"])
    assert out.exit_code == 0, out.output
    assert Stub.made == [("mail._domainkey", "TXT", "v=DKIM1; k=rsa; p=MIIB")]
    assert CliRunner().invoke(cli.app, [*base, "other.fr", "x", "TXT", "y"]).exit_code != 0
