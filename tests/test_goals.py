"""Conversions: goals sent by the tracker script, joined to the visitors counted from the logs."""

from __future__ import annotations

import json
from datetime import date

import server
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.goals import record
from mas.host import FixtureHost
from mas.sitestats import SiteStats

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Safari/605.1.15"
SITE = "https://shop.example.com"


def make(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password("correct horse battery"))
    db.create_app("shop", name="Shop", repo="acme/shop", branch="main", type="static", domain="shop.example.com",
                  aliases=json.dumps(["www.shop.example.com"]))
    return host, db


def test_goals_are_counted_once_per_visitor_and_filtered(tmp_path):
    _, db = make(tmp_path)
    today = date(2026, 11, 12)
    assert record(db, SITE, "1.1.1.1", UA, "book", today)
    assert record(db, SITE, "1.1.1.1", UA, "book", today)  # a second click: a hit, not a visitor
    assert record(db, "https://www.shop.example.com", "1.1.1.1", UA, "tel", today)
    assert record(db, SITE, "2.2.2.2", UA, "book", today)
    # refused: unknown site, bots, bad names, the reserved total
    assert not record(db, "https://evil.example", "3.3.3.3", UA, "book", today)
    assert not record(db, SITE, "3.3.3.3", "Googlebot/2.1", "book", today)
    assert not record(db, SITE, "3.3.3.3", UA, "Book Now!", today)
    assert not record(db, SITE, "3.3.3.3", UA, "_any", today)
    rows = {r["goal"]: r for r in db.site_goals("shop", "2026-11-01")}
    assert (rows["book"]["hits"], rows["book"]["visitors"]) == (3, 2)
    assert (rows["tel"]["hits"], rows["tel"]["visitors"]) == (1, 1)
    assert (rows["_any"]["hits"], rows["_any"]["visitors"]) == (4, 2)  # one visitor, whatever they clicked
    for i in range(40):  # a site cannot invent unlimited goal names
        record(db, SITE, "4.4.4.4", UA, f"g{i}", today)
    assert len([r for r in db.site_goals("shop", "2026-11-01") if r["goal"] != "_any"]) == 30


def test_report_gives_conversion_rates(tmp_path):
    host, db = make(tmp_path)
    ua = lambda n: UA + f" {n}"  # noqa: E731
    lines = [f'10.0.0.{i} - - [12/Nov/2026:10:00:00 +0100] "GET / HTTP/2.0" 200 5 "-" "{ua(i)}"' for i in range(1, 11)]
    host.write_text("/var/log/nginx/mas-app-shop.access.log", "\n".join(lines) + "\n")
    for i in (1, 2, 3):
        record(db, SITE, f"10.0.0.{i}", ua(i), "book", date(2026, 11, 12))
    record(db, SITE, "10.0.0.1", ua(1), "tel", date(2026, 11, 12))
    report = SiteStats(host, Config(), db).report(db.get_app("shop"), days=7, today=date(2026, 11, 12))
    assert report["totals"]["visitors"] == 10
    assert report["conversion"] == {"visitors": 3, "rate": 30.0}
    assert report["goals"][0] == {"goal": "book", "hits": 3, "visitors": 3, "rate": 30.0}
    assert report["goals"][1]["goal"] == "tel" and report["days"][-1]["converted"] == 3


def test_script_and_public_beacon(tmp_path):
    host, db = make(tmp_path)
    client = TestClient(create_app(host, Config(cookie_secure=False), db, background=False))
    js = client.get("/t.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"] and "/t/e" in js.text
    # cross-origin, no session, always 204 — even for garbage
    ok = client.post("/t/e", content=json.dumps({"g": "book"}), headers={"origin": SITE, "user-agent": UA,
                                                                          "content-type": "text/plain"})
    assert ok.status_code == 204
    assert client.post("/t/e", content="garbage", headers={"origin": SITE}).status_code == 204
    assert client.post("/t/e", content=json.dumps({"g": "x"}), headers={"origin": "https://evil.example"}).status_code == 204
    goals = db.site_goals("shop", "2000-01-01")
    assert [g["goal"] for g in goals] == ["_any", "book"]


def test_cookie_banner_config_script_and_decisions(tmp_path):
    from mas import cookies
    host, db = make(tmp_path)
    client = TestClient(create_app(host, Config(cookie_secure=False), db, background=False))
    csrf = client.post("/api/login", json={"username": "admin", "password": "correct horse battery"}).json()["csrf"]
    h = {"x-csrf-token": csrf}

    # off by default: the public config says nothing
    assert client.get("/t/c", params={"h": "shop.example.com"}).json() == {"enabled": False}
    js = client.get("/cookies.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"] and "mas_consent" in js.text

    mine = client.get("/api/cms/sites/shop/cookies").json()
    assert mine["config"]["enabled"] is False and mine["stats"]["total"] == 0
    r = client.put("/api/cms/sites/shop/cookies", headers=h, json={
        "enabled": True, "position": "bottom", "accent": "#ff6600", "categories": ["analytics", "marketing"],
        "policy_url": "/privacy", "title": "Cookies", "expiry_months": 6})
    assert r.status_code == 200, r.text
    for bad in ({"accent": "red"}, {"position": "top"}, {"categories": ["tracking"]}, {"expiry_months": 24},
                {"policy_url": "javascript:alert(1)"}, {"message": "x" * 501}):
        assert client.put("/api/cms/sites/shop/cookies", headers=h, json=bad).status_code == 400
    public = client.get("/t/c", params={"h": "shop.example.com"})
    assert public.headers["access-control-allow-origin"] == "*"
    assert public.json()["accent"] == "#ff6600" and public.json()["categories"] == ["analytics", "marketing"]
    assert client.get("/t/c", params={"h": "evil.example"}).json() == {"enabled": False}  # unknown site

    for decision in ("accept", "accept", "reject", "custom", "bogus"):
        assert client.post("/t/k", content=json.dumps({"d": decision}),
                           headers={"origin": SITE, "content-type": "text/plain"}).status_code == 204
    stats = cookies.report(db, "shop")
    assert (stats["accept"], stats["reject"], stats["custom"], stats["accept_rate"]) == (2, 1, 1, 50.0)
    assert "ip" not in str(db.get_setting("cookies:shop"))


def test_consent_proof_is_kept_exported_and_forgotten(tmp_path):
    from mas import cookies
    host, db = make(tmp_path)
    client = TestClient(create_app(host, Config(cookie_secure=False), db, background=False))
    csrf = client.post("/api/login", json={"username": "admin", "password": "correct horse battery"}).json()["csrf"]
    h = {"x-csrf-token": csrf}
    client.put("/api/cms/sites/shop/cookies", headers=h, json={"enabled": True, "categories": ["analytics", "marketing"]})
    version = client.get("/t/c", params={"h": "shop.example.com"}).json()["version"]
    cid = "0123456789abcdef0123456789abcdef"
    sent = {"d": "custom", "i": cid, "c": {"analytics": True, "marketing": False, "evil": True}, "v": version}
    assert client.post("/t/k", content=json.dumps(sent), headers={"origin": SITE}).status_code == 204
    client.post("/t/k", content=json.dumps({"d": "accept", "i": "not hex!", "v": version}), headers={"origin": SITE})  # counted, no proof

    mine = client.get("/api/cms/sites/shop/cookies").json()
    assert mine["stats"]["total"] == 2 and mine["stats"]["logged"] == 1 and mine["stats"]["version"] == version
    assert mine["log"][0]["consent_id"] == cid and mine["log"][0]["categories"] == {"analytics": True, "marketing": False}
    csv = client.get("/api/cms/sites/shop/cookies/log.csv")
    assert csv.headers["content-type"].startswith("text/csv") and cid in csv.text
    assert csv.text.splitlines()[0] == "at,consent_id,decision,analytics,marketing,preferences,banner_version"
    assert csv.text.splitlines()[1].endswith(f"custom,true,false,,{version}")
    versions = client.get("/api/cms/sites/shop/cookies/versions").json()
    assert versions[0]["version"] == version and versions[0]["config"]["categories"] == ["analytics", "marketing"]

    # changing the banner text makes a new version, and old proofs keep pointing at what the visitor saw
    client.put("/api/cms/sites/shop/cookies", headers=h, json={"enabled": True, "categories": ["analytics"], "title": "New"})
    assert client.get("/t/c", params={"h": "shop.example.com"}).json()["version"] != version
    assert len(client.get("/api/cms/sites/shop/cookies/versions").json()) == 2
    # old proofs are forgotten after 13 months
    with db.tx() as c:
        c.execute("UPDATE consent_log SET at = '2020-01-01T00:00:00+00:00'")
    cookies.record(db, "shop.example.com", "accept", None, "f" * 16, {"analytics": True}, version)
    assert db.consent_log_count("shop") == 1


def test_consent_proofs_cannot_be_flooded(tmp_path, monkeypatch):
    from mas import cookies
    host, db = make(tmp_path)
    client = TestClient(create_app(host, Config(cookie_secure=False), db, background=False))
    csrf = client.post("/api/login", json={"username": "admin", "password": "correct horse battery"}).json()["csrf"]
    client.put("/api/cms/sites/shop/cookies", headers={"x-csrf-token": csrf}, json={"enabled": True})
    # one address: 30 choices a day, then nothing is counted or kept
    for n in range(35):
        client.post("/t/k", content=json.dumps({"d": "accept", "i": f"{n:016x}"}), headers={"origin": SITE})
    assert db.consent_log_count("shop") == 30 and cookies.report(db, "shop")["accept"] == 30
    # many addresses: past the proofs of the day, choices are still counted but no longer kept
    monkeypatch.setattr(cookies, "LOG_PER_DAY", 32)
    for n in range(5):
        assert cookies.record(db, "shop.example.com", "reject", None, f"{n + 100:016x}")
    assert db.consent_log_count("shop") == 32 and cookies.report(db, "shop")["reject"] == 5
    with db.tx() as c:  # a new day starts afresh
        c.execute("UPDATE consent_log SET at = '2026-01-01T00:00:00+00:00'")
    cookies.record(db, "shop.example.com", "accept", None, "a" * 16)
    assert db.consent_log_count("shop") == 33


def test_one_network_keeps_at_most_200_proofs_a_day_for_a_site(tmp_path):
    from mas import cookies
    host, db = make(tmp_path)
    client = TestClient(create_app(host, Config(cookie_secure=False), db, background=False))
    csrf = client.post("/api/login", json={"username": "admin", "password": "correct horse battery"}).json()["csrf"]
    client.put("/api/cms/sites/shop/cookies", headers={"x-csrf-token": csrf}, json={"enabled": True})
    n = 0
    for last in range(1, 9):  # eight addresses of one /24, 30 choices each
        visitor = TestClient(client.app, client=(f"198.51.100.{last}", 40000))
        for _ in range(30):
            n += 1
            visitor.post("/t/k", content=json.dumps({"d": "accept", "i": f"{n:016x}"}), headers={"origin": SITE})
    assert db.consent_log_count("shop") == 200 and cookies.report(db, "shop")["accept"] == 240


def test_made_up_visitors_only_count_as_hits_past_the_cap(tmp_path, monkeypatch):
    from mas import db as db_mod
    db = Database(tmp_path / "g.db")
    monkeypatch.setattr(db_mod, "GOAL_VISITORS_PER_DAY", 3)
    for i in range(6):
        assert db.add_goal("site", "2026-12-18", "signup", f"who{i}".encode(), 50)
    with db.tx() as c:
        rows = {r[0]: (r[1], r[2]) for r in c.execute("SELECT goal, hits, visitors FROM site_goals WHERE app_id = 'site'")}
        stored = c.execute("SELECT COUNT(*) FROM goal_visitors").fetchone()[0]
    assert rows["signup"] == (6, 3)
    assert stored == 6  # 3 for the goal, 3 for _any


def test_consent_counted_per_provider_network():
    """One IPv6 /48 holds 65,536 /64s: the per-network limit counts them as one sender."""
    from mas.auth import network_key
    assert network_key("2001:db8:1:2::5") == network_key("2001:db8:1:ffff::9") == "net:2001:db8:1::/48"
    assert network_key("203.0.113.7") == network_key("203.0.113.200") == "net:203.0.113.0/24"
    assert network_key("::ffff:203.0.113.7") == "net:203.0.113.0/24"
    assert network_key("testclient") == "testclient"


def test_rotating_ipv6_addresses_share_one_network_limit(tmp_path, monkeypatch):
    """One sender with a /48 has endless addresses: past the per-network limit, goals are not written anymore."""
    host, db = make(tmp_path)
    app = create_app(host, Config(cookie_secure=False), db, background=False)
    calls = []
    monkeypatch.setattr("mas.goals.record", lambda *a, **k: calls.append(a) or True)
    for i in range(1300):
        TestClient(app, client=(f"2001:db8:1:{i:x}::1", 4000)).post(
            "/t/e", content=json.dumps({"g": "book"}), headers={"origin": SITE, "user-agent": UA})
    assert len(calls) == 1200
    other = TestClient(app, client=("2001:db8:2::1", 4000))
    assert other.post("/t/e", content=json.dumps({"g": "book"}), headers={"origin": SITE}).status_code == 204
    assert len(calls) == 1201  # another network still counts
