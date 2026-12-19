"""Visits counted from nginx access logs."""

from __future__ import annotations

import json
import gzip
from datetime import date

import server

from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost
from mas.sitestats import SiteStats, count

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Safari/605.1.15"


def line(ip, day, path, status=200, agent=UA, method="GET"):
    return f'{ip} - - [{day}/Oct/2026:10:00:00 +0200] "{method} {path} HTTP/2.0" {status} 512 "-" "{agent}"'


def test_count_pages_people_and_requests():
    days = count([
        line("1.1.1.1", "20", "/"), line("1.1.1.1", "20", "/"), line("1.1.1.1", "20", "/assets/a.jpg"),
        line("2.2.2.2", "20", "/oeuvres?x=1"), line("3.3.3.3", "20", "/", agent="Googlebot/2.1"),
        line("4.4.4.4", "20", "//.env.save", status=404), line("4.4.4.4", "20", "/wp-login.php"),
        line("5.5.5.5", "20", "/contact", method="POST"), line("1.1.1.1", "21", "/"), "garbage",
    ])
    d20 = days["2026-10-20"]
    assert d20["requests"] == 8 and d20["pageviews"] == 3 and d20["visitors"] == 2
    assert d20["pages"] == {"/": 2, "/oeuvres": 1}
    assert days["2026-10-21"]["visitors"] == 1


def test_report_reads_rotated_logs_and_keeps_the_history(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_app("bb", name="bb", repo="acme/bb", branch="main", type="static", domain="bb.example.com")
    log = "/var/log/nginx/mas-app-bb.access.log"
    host.write_text(log, line("1.1.1.1", "21", "/") + "\n")
    host.write_text(f"{log}.1", line("1.1.1.1", "20", "/") + "\n" + line("2.2.2.2", "20", "/a") + "\n")
    real = host.real(f"{log}.2.gz")
    real.write_bytes(gzip.compress((line("9.9.9.9", "19", "/old") + "\n").encode()))
    stats = SiteStats(host, Config(), db)
    app = db.get_app("bb")
    r = stats.report(app, days=7, today=date(2026, 10, 21))
    by_day = {d["day"]: d for d in r["days"]}
    assert by_day["2026-10-19"]["visitors"] == 1 and by_day["2026-10-20"]["pageviews"] == 2
    assert r["totals"]["pageviews"] == 4 and r["top_pages"][0] == {"path": "/", "views": 2}
    assert len(r["days"]) == 7 and r["tracked_since"] == "2026-10-19"
    # rotated away: the days stay in the database
    host.remove(f"{log}.2.gz")
    stats.refresh(app, force=True)
    assert stats.report(app, days=7, today=date(2026, 10, 21))["totals"]["pageviews"] == 4
    assert "1.1.1.1" not in str(db.site_stats("bb", "2026-01-01"))  # no IP kept


def test_only_new_lines_are_read_and_rotation_is_followed(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_app("bb", name="bb", repo="acme/bb", branch="main", type="static", domain="bb.example.com")
    app, log = db.get_app("bb"), "/var/log/nginx/mas-app-bb.access.log"
    today = date.today()
    dd = f"{today.day:02d}"
    mon = today.strftime("%b")

    def ln(ip, path="/"):
        return f'{ip} - - [{dd}/{mon}/{today.year}:10:00:00 +0200] "GET {path} HTTP/2.0" 200 5 "-" "{UA}"\n'

    stats = SiteStats(host, Config(), db)
    host.write_text(log, ln("1.1.1.1") + ln("2.2.2.2"))
    stats.refresh(app, force=True)
    real = host.real(log)
    with open(real, "a") as fh:  # nginx keeps writing
        fh.write(ln("1.1.1.1", "/a") + ln("3.3.3.3") + '9.9.9.9 - - [half a line')
    reads = []
    original = host.read_from
    host.read_from = lambda p, o, n: reads.append((p, o)) or original(p, o, n)
    stats.refresh(app, force=True)
    assert reads and reads[0][1] > 0  # from where it stopped, not from the start
    row = db.site_stats("bb", today.isoformat())[0]
    assert row["pageviews"] == 4 and row["visitors"] == 3  # 1.1.1.1 counted once
    # rotation: the log becomes .1 (with its unread end), a new one starts
    with open(real, "a") as fh:
        fh.write("]\n" + ln("4.4.4.4"))
    real.rename(real.with_name(real.name + ".1"))
    host.write_text(log, ln("5.5.5.5") + ln("2.2.2.2"))
    stats.refresh(app, force=True)
    row = db.site_stats("bb", today.isoformat())[0]
    assert row["pageviews"] == 7 and row["visitors"] == 5  # 4.4.4.4 (end of .1), 5.5.5.5; 2.2.2.2 already came
    stats.refresh(app, force=True)  # nothing new
    assert db.site_stats("bb", today.isoformat())[0]["pageviews"] == 7


def test_a_site_of_the_server_is_counted_from_the_shared_log(tmp_path):
    """blog.example.com writes to the shared access.log: its lines of mas-hosts.access.log are counted."""
    from mas.sitestats import HOSTS_LOG, service_target
    from mas.state import Scanner
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    config = Config()
    svc = Scanner(host, config, db).get("blog.example.com")
    target = service_target(svc, db.list_apps(), config.apps_dir)
    assert target["own_log"] is False and target["hosts"] == ["blog.example.com", "www.blog.example.com"]
    host.write_text(HOSTS_LOG, "\n".join([
        "blog.example.com " + line("1.1.1.1", "21", "/"), "www.blog.example.com " + line("2.2.2.2", "21", "/a"),
        "docs.example.com " + line("3.3.3.3", "21", "/"), "BLOG.example.com " + line("1.1.1.1", "21", "/b"),
    ]) + "\n")
    stats = SiteStats(host, config, db)
    report = stats.report(target, days=7, today=date(2026, 10, 21))
    assert report["totals"] == {"requests": 3, "pageviews": 3, "visitors": 2}
    host.write_text(HOSTS_LOG, host.read_text(HOSTS_LOG) + "blog.example.com " + line("4.4.4.4", "21", "/") + "\n")
    stats._done.clear()
    assert stats.report(target, days=7, today=date(2026, 10, 21))["totals"]["requests"] == 4


class FakeGeo:
    """Countries by address prefix; stands in for the DB-IP file."""

    def country(self, ip):
        return {"1": "FR", "2": "US"}.get(ip[0])

    def available(self):
        return True


def test_countries_are_counted_without_keeping_addresses(tmp_path):
    days = count([line("1.1.1.1", "20", "/"), line("1.1.1.1", "20", "/b"), line("2.2.2.2", "20", "/"),
                  line("1.1.1.9", "20", "/", agent=UA + " x"), line("9.9.9.9", "20", "/")], FakeGeo())
    assert days["2026-10-20"]["countries"] == {"FR": 2, "US": 1} and days["2026-10-20"]["visitors"] == 4

    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_app("bb", name="bb", repo="acme/bb", branch="main", type="static", domain="bb.example.com")
    log = "/var/log/nginx/mas-app-bb.access.log"
    host.write_text(log, line("1.1.1.1", "21", "/") + "\n")
    stats = SiteStats(host, Config(), db, geo=FakeGeo())
    app = db.get_app("bb")
    stats.refresh(app, force=True)
    host.write_text(log, line("1.1.1.1", "21", "/") + "\n" + line("1.1.1.1", "21", "/b") + "\n"
                    + line("2.2.2.2", "21", "/") + "\n")  # same visitor again, one new
    stats.refresh(app, force=True)
    r = stats.report(app, days=7, today=date(2026, 10, 21))
    assert r["countries"] == [{"code": "FR", "visitors": 1}, {"code": "US", "visitors": 1}] and r["geo"] is True
    assert "1.1.1.1" not in str(db.site_stats("bb", "2026-01-01"))


def test_geo_install_and_lookup(tmp_path):
    import gzip as gz
    from mas.geo import Geo, GeoError
    calls = []

    def fake_download(url, dest):
        calls.append(url)
        if "2026-11" in url:
            raise OSError("not out yet")
        dest.write_bytes(gz.compress(b"not really a database"))

    geo = Geo(tmp_path, fake_download)
    assert geo.country("8.8.8.8") is None and not geo.available()
    result = geo.install(date(2026, 11, 3))
    assert result["month"] == "2026-10" and len(calls) == 2  # this month first, then the previous one
    assert geo.country("10.0.0.1") is None  # private, and the fake file is no database: never an error
    broken = Geo(tmp_path / "x", lambda url, dest: (_ for _ in ()).throw(OSError("offline")))
    try:
        broken.install(date(2026, 11, 3))
        raise AssertionError("should fail")
    except GeoError:
        pass


def test_cdn_visitors_are_set_aside_from_countries():
    from mas.cdn import is_cdn
    assert is_cdn("104.16.1.1") and is_cdn("2606:4700::1") and not is_cdn("8.8.8.8") and not is_cdn("nonsense")
    days = count([line("104.16.1.1", "20", "/"), line("1.1.1.1", "20", "/"), line("104.16.1.2", "20", "/", agent=UA + " y")], FakeGeo())
    assert days["2026-10-20"]["countries"] == {"_cdn": 2, "FR": 1}


def test_sources_devices_and_page_goals():
    from mas.sitestats import classify_device, classify_source, matches_goal_path
    own = {"shop.example.com"}
    assert classify_source("-", "", own) == "direct|"
    assert classify_source("https://www.google.fr/", "", own) == "search|google"
    assert classify_source("https://l.instagram.com/?u=x", "", own) == "social|instagram"
    assert classify_source("https://t.co/abc", "", own) == "social|x"
    assert classify_source("https://blog.example.org/post", "", own) == "ref|blog.example.org"
    assert classify_source("https://google.com/", "utm_source=Newsletter&utm_medium=mail", own) == "utm|newsletter"
    assert classify_source("https://shop.example.com/menu", "", own) == "direct|"
    assert classify_device("Mozilla/5.0 (iPhone; CPU iPhone OS 17) AppleWebKit Mobile/15E148 Safari/604.1") == ("mobile", "Safari")
    assert classify_device("Mozilla/5.0 (Windows NT 10.0) Chrome/120 Safari/537 Edg/120") == ("desktop", "Edge")
    assert classify_device("Mozilla/5.0 (Linux; Android 13; Pixel) Chrome/120 Safari/537")[0] == "tablet"  # no "Mobile": tablet
    assert matches_goal_path("/merci", ["/merci"]) == "/merci" and matches_goal_path("/blog/a", ["/blog/*"]) == "/blog/*"
    assert matches_goal_path("/other", ["/merci", "/blog/*"]) is None

    def hit(ip, path, ref="-", agent=UA, day="20"):
        return f'{ip} - - [{day}/Oct/2026:10:00:00 +0200] "GET {path} HTTP/2.0" 200 5 "{ref}" "{agent}"'
    days = count([hit("1.1.1.1", "/", "https://www.google.com/"), hit("1.1.1.1", "/merci"), hit("2.2.2.2", "/?utm_source=ads"),
                  hit("3.3.3.3", "/merci", "https://shop.example.com/")], own_hosts=own, goal_paths=["/merci"])
    d = days["2026-10-20"]
    assert d["sources"] == {"search|google": 1, "utm|ads": 1, "direct|": 1}  # the first page decides, once per visitor
    assert d["devices"]["device:desktop"] == 3 and d["devices"]["browser:Safari"] == 3
    assert d["reached"] == {"/merci": 2}


def test_report_has_sources_funnel_and_page_goals(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_app("bb", name="bb", repo="acme/bb", branch="main", type="static", domain="bb.example.com")
    db.set_setting("goals:bb", '{"paths": ["/merci"], "funnel": ["page:/merci"]}')
    log = "/var/log/nginx/mas-app-bb.access.log"
    today = date.today()
    stamp = today.strftime("%d/%b/%Y")
    mk = lambda ip, path, ref="-": f'{ip} - - [{stamp}:10:00:00 +0200] "GET {path} HTTP/2.0" 200 5 "{ref}" "{UA}"'  # noqa: E731
    host.write_text(log, "\n".join([mk("1.1.1.1", "/", "https://duckduckgo.com/"), mk("1.1.1.1", "/merci"), mk("2.2.2.2", "/")]) + "\n")
    stats = SiteStats(host, Config(), db)
    app = db.get_app("bb")
    r = stats.report(app, days=7, today=today)
    assert {s["name"] for s in r["sources"]} == {"duckduckgo", "" } and r["devices"] == {"desktop": 2}
    assert r["goals"][0]["goal"] == "page:/merci" and r["goals"][0]["visitors"] == 1
    assert r["funnel"] == [{"step": "visitors", "visitors": 2}, {"step": "page:/merci", "visitors": 1}]
    assert r["conversion"]["rate"] == 50.0 and r["goal_paths"] == ["/merci"]
    # more lines later: nobody is counted twice
    host.write_text(log, host.read_text(log) + mk("1.1.1.1", "/merci") + "\n" + mk("3.3.3.3", "/", "https://t.co/x") + "\n")
    stats.refresh(app, force=True)
    r = stats.report(app, days=7, today=today)
    assert r["goals"][0]["visitors"] == 1 and r["goals"][0]["hits"] == 2 and r["totals"]["visitors"] == 3


def test_visitors_cannot_grow_a_day_without_limit(tmp_path, monkeypatch):
    """utm_source, referrer and user agent are the visitor's: one day keeps the top sources and a capped
    number of visitor hashes, whatever arrives."""
    import mas.db as dbmod
    monkeypatch.setattr(dbmod, "SITE_VISITORS_PER_DAY", 50)
    db = dbmod.Database(tmp_path / "s.db")
    db.create_app("web", name="web", repo="acme/web", branch="main", type="static")
    hashes = {i.to_bytes(8, "big") for i in range(500)}
    traits = {h: {"source": f"utm|spam{int.from_bytes(h, 'big')}", "device": "Desktop", "browser": "Other"}
              for h in hashes}
    db.add_site_counts("web", "2026-12-01", 500, 500, hashes, {"/": 500}, 10, traits)
    db.add_site_counts("web", "2026-12-01", 500, 500, hashes, {"/": 500}, 10, traits)
    with db.tx() as c:
        kept = c.execute("SELECT count(*) FROM site_visitors WHERE app_id = 'web'").fetchone()[0]
        row = c.execute("SELECT visitors, sources FROM site_stats WHERE app_id = 'web'").fetchone()
    sources = json.loads(row["sources"])
    assert kept == 50 and len(sources) == dbmod.TOP_TRAITS and sources["other"] > 0
    assert row["visitors"] >= 500  # counted, though no longer all remembered


def test_a_recount_keeps_no_more_visitors_than_the_daily_cap(tmp_path, monkeypatch):
    import mas.db as dbmod
    monkeypatch.setattr(dbmod, "SITE_VISITORS_PER_DAY", 50)
    db = dbmod.Database(tmp_path / "s.db")
    db.create_app("web", name="web", repo="acme/web", branch="main", type="static")
    hashes = {i.to_bytes(8, "big") for i in range(500)}
    db.keep_site_visitors("web", "2026-11-01", {"2026-12-01": hashes})
    with db.tx() as c:
        kept = c.execute("SELECT count(*) FROM site_visitors WHERE app_id = 'web'").fetchone()[0]
    assert kept == 50


def test_the_visitor_hash_is_keyed_with_a_secret_of_the_day_kept_outside_the_database(tmp_path, monkeypatch):
    import hashlib
    import json
    from mas import sitestats
    monkeypatch.setattr(sitestats, "VISITOR_KEYS", str(tmp_path / "run/visitor-keys.json"))
    monkeypatch.setattr(sitestats, "_keys", {})
    a = sitestats.visitor_hash("2026-12-10", "203.0.113.9", "Firefox")
    assert a == sitestats.visitor_hash("2026-12-10", "203.0.113.9", "Firefox")  # one visitor, one hash in a day
    assert a != hashlib.blake2b(b"2026-12-10|203.0.113.9|Firefox", digest_size=8).digest()  # not guessable
    sitestats._keys.clear()  # another process (or a restart) finds the same secret
    assert a == sitestats.visitor_hash("2026-12-10", "203.0.113.9", "Firefox")
    for d in range(11, 16):
        sitestats.visitor_hash(f"2026-12-{d}", "203.0.113.9", "Firefox")
    kept = json.loads((tmp_path / "run/visitor-keys.json").read_text())
    assert sorted(kept) == ["2026-12-13", "2026-12-14", "2026-12-15"]  # older secrets forgotten
    assert (tmp_path / "run/visitor-keys.json").stat().st_mode & 0o777 == 0o600
