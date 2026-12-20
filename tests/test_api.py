"""HTTP API: auth, 2FA, CSRF, rate limiting, services, actions."""

from __future__ import annotations

import time
from pathlib import Path

import pyotp
import pytest
import server
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost

PASSWORD = "correct horse battery"


@pytest.fixture
def env(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    uid = db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(host, Config(cookie_secure=False), db, background=False)
    return TestClient(app), db, uid, host


def login(client, otp=None):
    r = client.post("/api/login", json={"username": "admin", "password": PASSWORD, "otp": otp})
    assert r.status_code == 200, r.text
    return r.json()["csrf"]


def test_requires_auth(env):
    client, *_ = env
    assert client.get("/api/services").status_code == 401
    assert client.get("/api/health").json()["ok"] is True


def test_login_sets_strict_httponly_cookie(env):
    client, *_ = env
    r = client.post("/api/login", json={"username": "admin", "password": PASSWORD})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert client.get("/api/services").status_code == 200


def test_wrong_password_and_unknown_user(env):
    client, *_ = env
    for user in ("admin", "nobody"):
        r = client.post("/api/login", json={"username": user, "password": "nope"})
        assert r.status_code == 401 and r.json()["detail"] == "invalid"


def test_rate_limit(env):
    client, *_ = env
    for _ in range(5):
        client.post("/api/login", json={"username": "admin", "password": "wrong"})
    r = client.post("/api/login", json={"username": "admin", "password": PASSWORD})
    assert r.status_code == 429


def test_totp_login_flow_and_replay(env):
    client, db, uid, _ = env
    secret = auth.new_totp_secret()
    db.update_user(uid, totp_secret=secret)
    r = client.post("/api/login", json={"username": "admin", "password": PASSWORD})
    assert r.status_code == 401 and r.json()["detail"] == "otp_required"
    r = client.post("/api/login", json={"username": "admin", "password": PASSWORD, "otp": "000000"})
    assert r.json()["detail"] == "otp_invalid"
    code = pyotp.TOTP(secret).now()
    login(client, code)
    # the same code cannot be used twice
    r = client.post("/api/login", json={"username": "admin", "password": PASSWORD, "otp": code})
    assert r.json()["detail"] == "otp_invalid"


def test_totp_enrollment_from_dashboard(env):
    client, db, uid, _ = env
    csrf = login(client)
    h = {"X-CSRF-Token": csrf}
    assert client.post("/api/account/totp/setup", json={"password": "bad"}, headers=h).status_code == 403
    setup = client.post("/api/account/totp/setup", json={"password": PASSWORD}, headers=h).json()
    assert setup["uri"].startswith("otpauth://totp/Mas:admin") and "<svg" in setup["qr_svg"]
    assert client.post("/api/account/totp/enable", json={"code": "123456"}, headers=h).status_code == 400
    code = pyotp.TOTP(setup["secret"]).now()
    assert client.post("/api/account/totp/enable", json={"code": code}, headers=h).status_code == 200
    assert db.get_user("admin")["totp_secret"] == setup["secret"]
    assert client.get("/api/session").json()["totp_enabled"] is True


def test_recovery_codes(env):
    client, db, uid, _ = env
    csrf = login(client)
    h = {"X-CSRF-Token": csrf}
    setup = client.post("/api/account/totp/setup", json={"password": PASSWORD}, headers=h).json()
    code = pyotp.TOTP(setup["secret"]).now()
    codes = client.post("/api/account/totp/enable", json={"code": code}, headers=h).json()["recovery_codes"]
    assert len(codes) == 10 and len(set(codes)) == 10
    assert db.count_recovery_codes(uid) == 10
    fresh = TestClient(client.app, base_url=str(client.base_url))
    # a recovery code replaces the app's code at sign-in, once
    r = fresh.post("/api/login", json={"username": "admin", "password": PASSWORD, "otp": codes[0]})
    assert r.status_code == 200 and db.count_recovery_codes(uid) == 9
    r = TestClient(client.app).post("/api/login", json={"username": "admin", "password": PASSWORD, "otp": codes[0]})
    assert r.json()["detail"] == "otp_invalid"
    # regenerating invalidates the old set; disabling 2FA removes them
    new = client.post("/api/account/recovery", json={"password": PASSWORD, "code": codes[1]}, headers=h).json()["recovery_codes"]
    assert db.count_recovery_codes(uid) == 10 and not set(new) & set(codes)
    r = TestClient(client.app).post("/api/login", json={"username": "admin", "password": PASSWORD, "otp": codes[2]})
    assert r.json()["detail"] == "otp_invalid"
    db.update_user(uid, totp_secret=None)
    assert db.count_recovery_codes(uid) == 0


def test_csrf_and_origin_checks(env):
    client, *_ = env
    csrf = login(client)
    assert client.post("/api/scan").status_code == 403
    assert client.post("/api/scan", headers={"X-CSRF-Token": "forged"}).status_code == 403
    r = client.post("/api/scan", headers={"X-CSRF-Token": csrf, "Origin": "https://evil.example"})
    assert r.status_code == 403
    assert client.post("/api/scan", headers={"X-CSRF-Token": csrf}).status_code == 200


def test_services_and_detail(env):
    client, *_ = env
    login(client)
    data = client.get("/api/services").json()
    by_id = {s["id"]: s for s in data["services"]}
    assert by_id["api.example.com"]["actions"] == ["start", "stop", "restart", "reload", "enable", "disable"]
    assert by_id["api.example.com"]["confirm_actions"] == ["disable", "restart", "stop"]
    assert by_id["docs.example.com"]["actions"] == ["reload"]
    assert by_id["unknown-python3"]["actions"] == []
    assert client.get("/api/services/nope").status_code == 404
    assert "history" in client.get("/api/services/api.example.com").json()


def test_action_runs_allowlisted_command_and_is_audited(env):
    client, db, _, host = env
    h = {"X-CSRF-Token": login(client)}
    host._commands["systemctl restart api.service"] = {"returncode": 0}
    r = client.post("/api/services/api.example.com/actions/restart", headers=h)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert ["systemctl", "restart", "api.service"] in host.executed
    assert client.post("/api/services/api.example.com/actions/rm", headers=h).status_code == 400
    assert client.post("/api/services/unknown-python3/actions/stop", headers=h).status_code == 400
    actions = [(e["action"], e["ok"]) for e in db.history("api.example.com")]
    assert ("restart", True) in actions and ("rm", False) in actions


def test_nginx_reload_refused_when_config_is_invalid(env):
    client, _, _, host = env
    h = {"X-CSRF-Token": login(client)}
    host._commands["nginx -t"] = {"returncode": 1, "stderr": "nginx: [emerg] unexpected '}'"}
    r = client.post("/api/nginx/reload", headers=h)
    assert r.status_code == 409 and "emerg" in r.json()["detail"]
    assert ["systemctl", "reload", "nginx"] not in host.executed

    host._commands["nginx -t"] = {"returncode": 0, "stderr": "syntax is ok"}
    host._commands["systemctl reload nginx"] = {"returncode": 0}
    assert client.post("/api/nginx/reload", headers=h).status_code == 200
    assert ["systemctl", "reload", "nginx"] in host.executed


def test_patch_labels_and_type_override(env):
    client, *_ = env
    h = {"X-CSRF-Token": login(client)}
    r = client.patch("/api/services/shop.example.com", json={"display_name": "Old shop", "type": "php"}, headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["display_name"] == "Old shop" and body["type"] == "php" and body["type_source"] == "manual"
    body = client.patch("/api/services/shop.example.com", json={"type": None}, headers=h).json()
    assert body["type"] == "unknown" and body["type_source"] == "detected" and body["display_name"] == "Old shop"
    assert client.patch("/api/services/shop.example.com", json={"type": "cobol"}, headers=h).status_code == 422


def test_logout_and_expired_session(env):
    client, db, *_ = env
    h = {"X-CSRF-Token": login(client)}
    assert client.post("/api/logout", headers=h).status_code == 200
    assert client.get("/api/services").status_code == 401

    login(client)
    with db.tx() as c:
        c.execute("UPDATE sessions SET expires_at = ?", (time.time() - 1,))
    assert client.get("/api/services").status_code == 401


def test_password_change_signs_out_other_sessions(env):
    client, *_ = env
    other = TestClient(client.app)
    login(other)
    h = {"X-CSRF-Token": login(client)}
    r = client.post("/api/account/password", json={"current": PASSWORD, "new": "short"}, headers=h)
    assert r.status_code == 400
    r = client.post("/api/account/password", json={"current": PASSWORD, "new": "another long password"}, headers=h)
    assert r.status_code == 200
    assert other.get("/api/services").status_code == 401
    assert client.get("/api/services").status_code == 200


def test_security_headers(env):
    client, *_ = env
    r = client.get("/api/health")
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"


def test_stats_of_a_service_and_restart_all_plan(env):
    client, db, _, host = env
    csrf = login(client)
    r = client.get("/api/services/blog.example.com/stats?days=7")
    assert r.status_code == 200 and r.json()["shared_log"] is True
    assert client.get("/api/services/systemd-mariadb/stats").json()["reason"] == "no-domain"
    host._commands = {"systemctl is-active *": {"output": "inactive\n"}, **host._commands}
    plan = client.get("/api/restart-all").json()
    assert plan["running"] is False and any(i["key"] == "unit:mariadb.service" for i in plan["plan"])
    assert client.post("/api/restart-all", json={"skip": []}).status_code in (401, 403)  # CSRF needed
    assert csrf


def test_maintenance_page_import_and_preview(env):
    client, db, _, host = env
    csrf = login(client)
    r = client.post("/api/maintenance/pages/import?name=Travaux", content=b"<html><head></head><body>Back soon</body></html>",
                    headers={"X-CSRF-Token": csrf, "Content-Type": "text/html"})
    assert r.status_code == 200, r.text
    page = r.json()["id"]
    overview = client.get("/api/maintenance").json()
    assert {p["id"] for p in overview["pages"]} >= {"default", page} and "your_ip" in overview
    client.cookies.clear()  # the preview needs no session: these files are public
    preview = client.get(f"/api/maintenance/pages/{page}/files/index.html")
    assert preview.status_code == 200 and f'<base href="/api/maintenance/pages/{page}/files/">' in preview.text
    assert "sandbox" in preview.headers["content-security-policy"]
    assert client.get(f"/api/maintenance/pages/{page}/files/../../x").status_code in (400, 404)


def test_remove_the_site_of_a_stopped_service(env):
    client, db, _, host = env
    csrf = login(client)
    token = auth.new_api_token()
    db.create_api_token("ci", auth.hash_token(token), db.get_user("admin")["id"], "write", None)
    denied = client.post("/api/services/shop.example.com/remove-site", json={"delete_certificate": True},
                         headers={"Authorization": f"Bearer {token}"})
    assert denied.status_code == 403  # certbot delete cannot be undone: never from a token
    assert client.get("/api/services/shop.example.com/remove-site").json()["possible"] is True
    running = client.get("/api/services/api.example.com/remove-site").json()
    assert running["possible"] is False and "stop it first" in running["reason"]
    host._commands = {**host._commands, "nginx -t": {"output": ""}, "systemctl reload nginx": {"output": ""}}
    files = client.get("/api/services/shop.example.com").json()["nginx_files"]
    r = client.post("/api/services/shop.example.com/remove-site", json={"delete_certificate": False},
                    headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    assert all(not host.exists(f) for f in files)
    assert client.get("/api/services/shop.example.com").status_code == 404


def test_old_statistics_address_moves_to_audience(tmp_path):
    """Blocklists (EasyPrivacy "/cms/stats/*") block every file under /cms/stats/: the page lives at /cms/audience/."""
    from fastapi.testclient import TestClient
    import server
    from mas.api import create_app
    from mas.config import Config
    from mas.db import Database
    from mas.host import FixtureHost
    web = Path(__file__).resolve().parent.parent / "web" / "app" / "cms"
    assert (web / "audience" / "page.tsx").is_file() and not (web / "stats").exists()
    app = create_app(FixtureHost(server.build(tmp_path / "srv")), Config(cookie_secure=False), Database(tmp_path / "m.db"),
                     background=False)
    c = TestClient(app, follow_redirects=False)
    for old, new in (("/cms/stats/?app=x", "/cms/audience/?app=x"), ("/cms/stats", "/cms/audience/")):
        r = c.get(old)
        assert r.status_code == 301 and r.headers["location"] == new


def test_a_browser_sent_to_a_data_file_gets_the_page(tmp_path):
    """After an update an old tab falls back to /cms/seo/index.txt: show the page, not the raw payload."""
    from fastapi.testclient import TestClient
    import server
    from mas.api import create_app
    from mas.config import Config
    from mas.db import Database
    from mas.host import FixtureHost
    web = tmp_path / "out" / "cms" / "seo"
    web.mkdir(parents=True)
    (web / "index.html").write_text("<html>page</html>")
    (web / "index.txt").write_text("1:payload")
    app = create_app(FixtureHost(server.build(tmp_path / "srv")), Config(cookie_secure=False), Database(tmp_path / "m.db"),
                     background=False, web_dir=tmp_path / "out")
    c = TestClient(app, follow_redirects=False)
    r = c.get("/cms/seo/index.txt?app=x&_rsc=1", headers={"Accept": "text/html,*/*"})
    assert r.status_code == 302 and r.headers["location"] == "/cms/seo/?app=x"
    rsc = c.get("/cms/seo/index.txt", headers={"RSC": "1", "Accept": "*/*"})
    assert rsc.status_code == 200 and rsc.text == "1:payload" and rsc.headers["cache-control"] == "no-cache"
    # never a way out of this site: "//evil.example/index.txt" would have sent the browser to evil.example
    for evil in ("//evil.example/index.txt", "/%2Fevil.example/index.txt", "/\\evil.example/index.txt"):
        r = c.get(evil, headers={"Accept": "text/html"})
        assert not (r.headers.get("location") or "").startswith(("//", "/\\")), (evil, r.headers.get("location"))


def test_wrong_passwords_from_elsewhere_do_not_lock_out_a_known_device(env):
    client, *_ = env
    mine = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0", "X-Real-IP": "203.0.113.7"}
    assert client.post("/api/login", json={"username": "admin", "password": PASSWORD}, headers=mine).status_code == 200
    client.cookies.clear()
    for n in range(5):  # someone else, from other addresses, knows the name
        other = {"User-Agent": "curl/8", "X-Real-IP": f"198.51.100.{n}"}
        assert client.post("/api/login", json={"username": "admin", "password": "x"}, headers=other).status_code == 401
    other = {"User-Agent": "curl/8", "X-Real-IP": "198.51.100.50"}
    assert client.post("/api/login", json={"username": "admin", "password": PASSWORD}, headers=other).status_code == 429
    # the administrator, from the network and browser they signed in with before, still gets in
    again = {**mine, "X-Real-IP": "203.0.113.9"}
    assert client.post("/api/login", json={"username": "admin", "password": PASSWORD}, headers=again).status_code == 200
    client.cookies.clear()
    for _ in range(5):  # and a known device still has its own limit
        client.post("/api/login", json={"username": "admin", "password": "x"}, headers=again)
    assert client.post("/api/login", json={"username": "admin", "password": PASSWORD}, headers=again).status_code == 429


def test_a_flood_of_addresses_never_locks_the_administrator_out(env):
    """A full table of failed addresses forgets the oldest instead of refusing every new one."""
    client, *_ = env
    limiter = auth.RateLimiter(max_hits=10, window_seconds=900, evict=True)
    limiter.MAX_KEYS = 50
    for i in range(200):
        limiter.hit(f"2001:db8:{i:x}::1")
    assert not limiter.blocked("198.51.100.7")
    assert client.post("/api/login", json={"username": "admin", "password": PASSWORD}).status_code == 200


def test_the_second_factor_has_a_budget_on_signed_in_routes(env):
    client, db, uid, _ = env
    secret = auth.new_totp_secret()
    db.update_user(uid, totp_secret=secret)
    csrf = login(client, pyotp.TOTP(secret).now())
    h = {"X-CSRF-Token": csrf}
    codes = [client.post("/api/account/totp/disable", json={"password": PASSWORD, "code": "000000"},
                         headers=h).status_code for _ in range(6)]
    assert codes[:5] == [403] * 5 and codes[5] == 429  # a stolen session and password cannot try every code
    assert db.get_user_by_id(uid)["totp_secret"] == secret


def test_a_password_change_revokes_the_api_tokens(env):
    client, db, uid, _ = env
    h = {"X-CSRF-Token": login(client)}
    token = client.post("/api/tokens", json={"name": "ci", "password": PASSWORD}, headers=h).json()["token"]
    assert TestClient(client.app).get("/api/services", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    r = client.post("/api/account/password", json={"current": PASSWORD, "new": "another long passphrase"}, headers=h)
    assert r.status_code == 200 and r.json()["tokens_revoked"] == 1
    assert TestClient(client.app).get("/api/services", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_a_made_up_name_never_reaches_the_count_of_a_known_device(env):
    """'admin|<network>|<browser>' typed as a name was the very key of the administrator's known device."""
    client, *_ = env
    mine = {"User-Agent": "curl/8", "X-Real-IP": "203.0.113.7"}  # a browser Mas cannot name: "other on other"
    assert client.post("/api/login", json={"username": "admin", "password": PASSWORD}, headers=mine).status_code == 200
    client.cookies.clear()
    forged = "admin|203.0.113.0/24|other on other"
    for n in range(6):
        client.post("/api/login", json={"username": forged, "password": "x"},
                    headers={"User-Agent": "curl/8", "X-Real-IP": f"198.51.100.{n}"})
    assert client.post("/api/login", json={"username": "admin", "password": PASSWORD}, headers=mine).status_code == 200
