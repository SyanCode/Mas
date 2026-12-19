"""Regression tests for the security review (one test per finding)."""

from __future__ import annotations

import hashlib
import hmac
import json

import pyotp
import pytest
import server
from fastapi.testclient import TestClient

from mas import auth, templates
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.deploy import DeployError, validate_commands
from mas.host import FixtureHost

PASSWORD = "correct horse battery"


@pytest.fixture
def api(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    host._commands["*"] = {"returncode": 0}
    db = Database(tmp_path / "mas.db")
    uid = db.create_user("admin", auth.hash_password(PASSWORD))
    config = Config(cookie_secure=False, github_app_id=1, github_webhook_secret="hooksecret",
                    secret_key_path="/etc/mas/secret.key")
    app = create_app(host, config, db, background=False)
    app.state.deployer.enqueue = lambda *a, **k: 1
    client = TestClient(app)
    csrf = client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]
    return client, db, uid, {"X-CSRF-Token": csrf}


def test_commands_cannot_inject_unit_lines():
    with pytest.raises(DeployError):
        validate_commands(None, "node server.js\nExecStartPre=+/bin/sh -c 'id > /tmp/pwned'", None)
    with pytest.raises(DeployError):
        validate_commands("npm run build\r\nrm -rf /", None, None)
    validate_commands("npm ci && npm run build", ".venv/bin/uvicorn main:app --port $PORT", "dist/site")


@pytest.mark.parametrize("root_dir", ["../../etc", "public/../../..", "/etc", "a//b", "..", "x/.."])
def test_root_dir_cannot_escape_the_release(root_dir):
    with pytest.raises(DeployError):
        validate_commands(None, None, root_dir)


def test_api_rejects_injection_in_app_settings(api):
    client, db, _, h = api
    db.create_app("web", name="web", repo="acme/web", branch="main", type="static")
    assert client.patch("/api/apps/web", json={"root_dir": "../../etc"}, headers=h).status_code == 400
    r = client.patch("/api/apps/web", json={"build_command": "make\nExecStartPre=+/bin/true"}, headers=h)
    assert r.status_code == 400


def test_github_paths_cannot_be_smuggled(api):
    client, *_ = api
    assert client.get("/api/github/branches?repo=../../user&installation_id=1").status_code == 400
    assert client.get("/api/github/detect?repo=acme/web&installation_id=1&ref=main%26x%3Dy").status_code == 400


def test_webhook_delivery_cannot_be_replayed(api):
    client, *_ = api
    raw = json.dumps({"zen": "hi"}).encode()
    sig = "sha256=" + hmac.new(b"hooksecret", raw, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": "ping", "X-Hub-Signature-256": sig, "X-GitHub-Delivery": "d-1"}
    assert client.post("/api/github/webhook", content=raw, headers=headers).status_code == 200
    assert client.post("/api/github/webhook", content=raw, headers=headers).status_code == 409


def test_replacing_2fa_needs_the_current_code(api):
    client, db, uid, h = api
    secret = auth.new_totp_secret()
    db.update_user(uid, totp_secret=secret)
    r = client.post("/api/account/totp/setup", json={"password": PASSWORD}, headers=h)
    assert r.status_code == 403
    r = client.post("/api/account/totp/setup", json={"password": PASSWORD, "code": pyotp.TOTP(secret).now()},
                    headers=h)
    assert r.status_code == 200


def test_password_checks_are_rate_limited_inside_a_session(api):
    client, _, _, h = api
    for _ in range(5):
        assert client.post("/api/account/totp/setup", json={"password": "nope"}, headers=h).status_code == 403
    assert client.post("/api/account/totp/setup", json={"password": PASSWORD}, headers=h).status_code == 429


def test_no_name_typed_at_sign_in_locks_the_password_checks_of_a_session(api):
    """A sign-in with the name "session-password:1" once shared the count of the owner's password checks."""
    client, db, uid, h = api
    for name in (f"session-password:{uid}", f"session-otp:{uid}"):
        for _ in range(5):
            client.post("/api/login", json={"username": name, "password": "x"},
                        headers={"X-Real-IP": "198.51.100.7"})
    r = client.post("/api/account/totp/setup", json={"password": PASSWORD}, headers=h)
    assert r.status_code == 200, r.text


def test_a_flood_of_names_does_not_push_an_account_lockout_out(api, monkeypatch):
    """The per-name count forgets the oldest names when full; an existing account keeps a count of its own."""
    client, db, uid, h = api
    user = db.get_user_by_id(uid)["username"]
    from mas import auth as auth_mod
    real_blocked = auth_mod.RateLimiter.blocked

    def forgetful(self, key):  # the per-name limiter after a flood: it forgot every name
        return False if getattr(self, "evict", False) and str(key).startswith("login:") else real_blocked(self, key)
    stranger = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:120.0) Gecko/20100101 Firefox/120.0"}
    for _ in range(5):
        client.post("/api/login", json={"username": user, "password": "wrong"}, headers=stranger)
    monkeypatch.setattr(auth_mod.RateLimiter, "blocked", forgetful)
    r = client.post("/api/login", json={"username": user, "password": PASSWORD}, headers=stranger)
    assert r.status_code == 429  # the account's own count still holds


def test_health_does_not_disclose_the_version(api):
    client, *_ = api
    assert client.get("/api/health").json() == {"ok": True}
    headers = client.get("/api/health").headers
    assert headers["cross-origin-opener-policy"] == "same-origin" and "camera=()" in headers["permissions-policy"]


def test_secure_session_cookie_uses_host_prefix(tmp_path):
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(FixtureHost(server.build(tmp_path / "srv")), Config(cookie_secure=True), db, background=False)
    r = TestClient(app, base_url="https://testserver").post("/api/login",
                                                              json={"username": "admin", "password": PASSWORD})
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-mas_session=") and "Secure" in cookie and "Path=/" in cookie


def test_generated_units_are_sandboxed():
    unit = templates.unit("web", "acme/web", "mas-web", "/srv/mas/apps/web/current", "/etc/mas/apps/web.env",
                          7100, "/usr/bin", "/usr/bin/npm start")
    for directive in ("NoNewPrivileges=yes", "CapabilityBoundingSet=\n", "PrivateDevices=yes", "ProtectHome=yes",
                      "RestrictSUIDSGID=yes", "User=mas-web"):
        assert directive in unit


# -- review of December 2026 ---------------------------------------------------------------------------------------


def test_release_log_hides_the_app_variables(tmp_path):
    from mas.deploy import ReleaseLog
    rlog = ReleaseLog(tmp_path / "1.log")
    rlog.hide(["s3cr3t-Value!", "production", "short", "a-very-long-plain-word-value"])
    rlog.line("DB_PASSWORD=s3cr3t-Value! NODE_ENV=production X=short Y=a-very-long-plain-word-value")
    rlog.close()
    text = (tmp_path / "1.log").read_text()
    assert "s3cr3t" not in text and "a-very-long-plain" not in text
    assert "NODE_ENV=production" in text and "X=short" in text

    # a short password is still a password: hidden when its name says so
    rlog = ReleaseLog(tmp_path / "2.log")
    rlog.hide({"DB_PASSWORD": "hunter2", "ADMIN_PASS": "correcthorsebattery", "NODE_ENV": "production", "MODE": "dark"})
    rlog.line("DB_PASSWORD=hunter2 ADMIN_PASS=correcthorsebattery NODE_ENV=production MODE=dark")
    rlog.close()
    text = (tmp_path / "2.log").read_text()
    assert "hunter2" not in text and "correcthorse" not in text
    assert "NODE_ENV=production" in text and "MODE=dark" in text


def test_restored_site_rules_and_maintenance_are_checked_again(tmp_path):
    import json

    from mas.db import Database
    from mas.maintenance import Maintenance
    from mas.siterules import SiteRules, nginx_rules
    db = Database(tmp_path / "mas.db")
    db.set_setting("siterules:site", json.dumps({"redirects": [
        {"from": "/a { return 200; }\nlog_format pwn '$arg_x';", "to": "/b", "code": 301}]}))
    rules = SiteRules.__new__(SiteRules)
    rules.db = db
    cfg = rules.get("site")
    assert cfg["redirects"] == [] and "pwn" not in nginx_rules("site", cfg)
    db.set_setting("maintenance:site", json.dumps({"page": "default", "allow": ["1.2.3.4;\n} evil {"]}))
    maint = Maintenance.__new__(Maintenance)
    maint.db = db
    assert maint.state("site") is None
    db.set_setting("maintenance:site", json.dumps({"page": "default", "allow": ["1.2.3.4"]}))
    assert maint.state("site")["allow"] == ["1.2.3.4/32"]


def test_webhooks_never_reach_private_addresses():
    from mas.notify import internal_address
    for name, addrs in (("meta", ["169.254.169.254"]), ("lo", ["127.0.0.1"]), ("lan", ["10.1.2.3"]),
                        ("v6", ["::1"]), ("mapped", ["::ffff:192.168.1.1"])):
        assert internal_address(name, lambda _n, a=addrs: a), name
    assert internal_address("169.254.169.254") == "169.254.169.254"
    assert internal_address("hooks.example.com", lambda _n: ["93.184.216.34"]) is None
    # a local NAT64 gateway and 6to4 embed an IPv4 address (Python 3.11 calls both ranges global)
    assert internal_address("64:ff9b:1::a9fe:a9fe")
    assert internal_address("2002:7f00:1::") == "127.0.0.1"
    assert internal_address("2002:5db8:d822::") is None  # 93.184.216.34: public


def test_smtp_password_is_dropped_when_the_server_changes(tmp_path):
    from mas.config import Config
    from mas.db import Database
    from mas.host import Host
    from mas.notify import Notifier
    (tmp_path / "secret.key").write_bytes(__import__("cryptography.fernet", fromlist=["Fernet"]).Fernet.generate_key())
    n = Notifier(Database(tmp_path / "mas.db"), Host(tmp_path), Config(secret_key_path="/secret.key"))
    base = {"host": "smtp.example.com", "port": 587, "security": "starttls", "user": "u", "from": "a@example.com"}
    n.set_smtp({**base, "password": "S3cret"})
    n.set_smtp({**base, "from": "b@example.com"})  # same server: the password stays
    assert n.smtp(reveal=True)["password"] == "S3cret"
    n.set_smtp({**base, "host": "evil.example", "security": "none"})
    assert n.smtp(reveal=True)["password"] == ""


def test_supabase_studio_refuses_wide_networks():
    import pytest

    from mas.supabase import SupabaseError, normalize_networks
    for wide in (["0.0.0.0/1", "128.0.0.0/1"], ["::/1"], ["10.0.0.0/7"]):
        with pytest.raises(SupabaseError):
            normalize_networks(wide)
    assert normalize_networks(["10.0.0.0/8", "203.0.113.4"]) == ["10.0.0.0/8", "203.0.113.4"]


def test_x_real_ip_is_believed_only_from_the_web_server(tmp_path):
    from mas.host import Host
    from mas.proxytrust import ProxyTrust, socket_uid
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/passwd").write_text("root:x:0:0::/root:/bin/sh\nwww-data:x:33:33::/var/www:/bin/sh\n"
                                         "mas-app-shop:x:990:990::/srv:/bin/false\n")
    (tmp_path / "proc/net").mkdir(parents=True)
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    # 127.0.0.1:40000 → 127.0.0.1:7070 owned by www-data (33); 127.0.0.1:40001 by an app user (990)
    (tmp_path / "proc/net/tcp").write_text(head
        + "   0: 0100007F:9C40 0100007F:1B9E 01 00000000:00000000 00:00000000 00000000    33        0 1 1\n"
        + "   1: 0100007F:9C41 0100007F:1B9E 01 00000000:00000000 00:00000000 00000000   990        0 2 1\n")
    (tmp_path / "proc/net/tcp6").write_text(head
        + "   0: 0000000000000000FFFF00000100007F:9C42 0000000000000000FFFF00000100007F:1B9E 01 0:0 0:0 0   990 0 3 1\n")
    host = Host(tmp_path)
    assert socket_uid(host, "127.0.0.1", 40000) == 33 and socket_uid(host, "127.0.0.1", 40001) == 990
    trust = ProxyTrust(host)
    assert trust.client_ip("127.0.0.1", 40000, "203.0.113.9") == "203.0.113.9"  # nginx
    assert trust.client_ip("127.0.0.1", 40001, "203.0.113.9") == "127.0.0.1"  # an app spoofing the header
    assert trust.client_ip("127.0.0.1", 40002, "203.0.113.9") == "127.0.0.1"  # the same through IPv4-mapped tcp6
    assert trust.client_ip("198.51.100.7", 40000, "203.0.113.9") == "198.51.100.7"  # never from outside
    # a connection gone before the lookup (reset right after sending) is not believed either
    assert trust.client_ip("127.0.0.1", 49999, "203.0.113.9") == "127.0.0.1"


def test_a_time_wait_socket_of_root_does_not_vouch_for_a_local_user(tmp_path):
    """The kernel lists every TIME_WAIT socket as root's: a user binding the same port again must not pass for root."""
    from mas.host import Host
    from mas.proxytrust import ProxyTrust, socket_uid
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/passwd").write_text("root:x:0:0::/root:/bin/sh\nmas-app-shop:x:990:990::/srv:/bin/false\n")
    (tmp_path / "proc/net").mkdir(parents=True)
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    (tmp_path / "proc/net/tcp").write_text(head
        # 127.0.0.1:41000 in TIME_WAIT towards the user's own listener (uid 0, inode 0), then their live one to Mas
        + "   0: 0100007F:A028 0100007F:2328 06 00000000:00000000 03:00000F00 00000000     0        0 0 3\n"
        + "   1: 0100007F:A028 0100007F:1B9E 01 00000000:00000000 00:00000000 00000000   990        0 7 1\n"
        # a live socket of root on the same local port but towards another program: not the one talking to Mas
        + "   2: 0100007F:A029 0100007F:2328 01 00000000:00000000 00:00000000 00000000     0        0 8 1\n"
        + "   3: 0100007F:A029 0100007F:1B9E 01 00000000:00000000 00:00000000 00000000   990        0 9 1\n")
    (tmp_path / "proc/net/tcp6").write_text(head)
    host = Host(tmp_path)
    mas = ("127.0.0.1", 7070)
    assert socket_uid(host, "127.0.0.1", 41000, mas) == 990
    assert socket_uid(host, "127.0.0.1", 41001, mas) == 990
    assert socket_uid(host, "127.0.0.1", 41001) is None  # two owners and no server to tell them apart
    trust = ProxyTrust(host)
    assert trust.client_ip("127.0.0.1", 41000, "203.0.113.9", mas) == "127.0.0.1"
    assert trust.client_ip("127.0.0.1", 41001, "203.0.113.9", mas) == "127.0.0.1"


def test_nat64_and_ipv4_compatible_addresses_are_internal():
    from mas.notify import internal_address
    for address in ("64:ff9b::7f00:1", "::127.0.0.1", "64:ff9b::a9fe:a9fe", "::1"):
        assert internal_address(address) is not None, address
    assert internal_address("64:ff9b::808:808") is None  # 8.8.8.8 through NAT64 stays public


def test_nginx_checks_links_from_the_release_down_including_the_served_folder():
    from mas import templates
    body = templates.static_body("/srv/mas/apps/x/current/public", "/srv/mas/apps/x/current")
    assert "disable_symlinks if_not_owner from=/srv/mas/apps/x/current;" in body
    assert "from=/srv/mas/apps/x/current;" in templates.php_body("/srv/mas/apps/x/current/web", "/run/php.sock",
                                                                 "/srv/mas/apps/x/current")
    assert "$document_root;" not in body


def test_root_never_blocks_on_a_fifo_nor_follows_a_link_of_a_release(tmp_path):
    import os
    from mas.host import Host
    host = Host.__new__(Host)
    host.root = tmp_path
    os.mkfifo(tmp_path / "package.json")
    assert host.read_text("/package.json") is None  # returns at once instead of waiting for a writer
    (tmp_path / "secret").write_text("k")
    os.symlink(tmp_path / "secret", tmp_path / "link.json")
    assert host.read_text("/link.json") == "k" and host.read_text("/link.json", follow=False) is None
