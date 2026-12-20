"""Alerts about the server: disk, certificates, nginx. Said once when they appear, once when they are gone."""

from __future__ import annotations

from collections import namedtuple

from mas.health import Check
from tests.test_notify import make

Usage = namedtuple("Usage", "total used free")
GB = 1024 ** 3


def setup(tmp_path):
    client, db, n, hooks, h = make(tmp_path)
    alerts = client.app.state.host_alerts
    state = {"used": 50, "checks": []}
    alerts.disk_usage = lambda path: Usage(100 * GB, state["used"] * GB, (100 - state["used"]) * GB)
    alerts.checks = lambda: state["checks"]
    r = client.put("/api/host-alerts", headers=h, json={"enabled": True, "emails": ["me@example.com"],
                                                        "webhook": "https://hooks.slack.com/services/T/B/X", "disk_percent": 90})
    assert r.status_code == 200 and r.json()["has_webhook"] and r.json()["webhook"] == ""
    return client, db, alerts, state, hooks, h


def test_settings_are_validated_and_sealed(tmp_path):
    client, db, alerts, state, hooks, h = setup(tmp_path)
    assert "hooks.slack.com" not in db.get_setting("hostalerts")
    assert client.put("/api/host-alerts", headers=h, json={"emails": ["nope"]}).status_code == 400
    assert client.put("/api/host-alerts", headers=h, json={"emails": [], "disk_percent": 10}).status_code == 400
    assert client.put("/api/host-alerts", headers=h, json={"emails": [], "webhook": "http://insecure"}).status_code == 400


def test_announces_once_then_resolution(tmp_path):
    client, db, alerts, state, hooks, h = setup(tmp_path)
    assert alerts.tick(now=1000, force=True) == []  # all fine: silence
    state["used"] = 95
    assert alerts.tick(now=1500, force=True) == []  # seen once: not yet said
    assert alerts.tick(now=2000, force=True)
    assert len(hooks) == 1 and "95%" in hooks[0][1]["message"]
    assert alerts.tick(now=3000, force=True) == []  # still there: not repeated
    assert len(hooks) == 1
    state["used"] = 40
    assert alerts.tick(now=3500, force=True) == []  # missing once: not yet resolved
    assert alerts.tick(now=4000, force=True)
    assert len(hooks) == 2 and hooks[1][1]["title"].endswith("Server back to normal")


def test_a_problem_that_flaps_says_nothing(tmp_path):
    client, db, alerts, state, hooks, h = setup(tmp_path)
    for i in range(6):  # bad at one look, fine at the next
        state["used"] = 95 if i % 2 == 0 else 40
        assert alerts.tick(now=1000 + i * 400, force=True) == []
    assert hooks == []


def test_certificate_errors_and_throttle(tmp_path):
    client, db, alerts, state, hooks, h = setup(tmp_path)
    state["checks"] = [Check("error", "certificates", "Certificate of shop.example.com expired", "since 3 days"),
                       Check("warning", "memory", "No swap")]
    assert alerts.tick(now=900, force=True) == []
    assert len(alerts.tick(now=1000, force=True)) == 1  # warnings do not wake anybody
    assert alerts.tick(now=1100) == []  # looked at less than 5 minutes ago


def test_off_by_default_and_api_tokens_excluded(tmp_path):
    client, db, n, hooks, h = make(tmp_path)
    assert client.get("/api/host-alerts").json()["enabled"] is False
    assert client.app.state.host_alerts.tick(force=True) == []
    from mas import auth
    assert not auth.api_token_allowed("/api/host-alerts")


def test_a_service_that_was_running_and_stops(tmp_path):
    from types import SimpleNamespace

    from mas.models import Service, Status
    client, db, alerts, state, hooks, h = setup(tmp_path)
    svcs = [Service(id="api", name="api", status=Status.RUNNING, domains=["api.example.com"]),
            Service(id="old", name="old", status=Status.STOPPED),  # never seen running: nothing to say
            Service(id="shop", name="shop", status=Status.RUNNING, unit="mas-app-shop.service")]
    alerts.scanner = SimpleNamespace(result=lambda: SimpleNamespace(services=svcs))
    assert alerts.tick(now=1000, force=True) == []
    svcs[0] = svcs[0].model_copy(update={"status": Status.STOPPED})
    assert alerts.tick(now=1500, force=True) == []
    assert alerts.tick(now=2000, force=True) == ["service:api"]
    assert "api is down" in hooks[-1][1]["message"]
    svcs[2] = svcs[2].model_copy(update={"status": Status.STOPPED})
    db.set_setting("asleep:shop", "1")  # asleep on purpose
    assert alerts.tick(now=3000, force=True) == []
    svcs[0] = svcs[0].model_copy(update={"status": Status.RUNNING})
    assert alerts.tick(now=3500, force=True) == []
    assert alerts.tick(now=4000, force=True) == ["service:api"]  # back: said once
    svcs[0] = svcs[0].model_copy(update={"status": Status.ERRORED})
    assert alerts.tick(now=4500, force=True) == []
    assert alerts.tick(now=5000, force=True) == ["service:api"]
    client.put("/api/host-alerts", headers=h, json={"enabled": True, "emails": ["me@example.com"], "services": False})
    svcs[0] = svcs[0].model_copy(update={"status": Status.RUNNING})
    assert alerts.tick(now=5500, force=True) == []
    assert alerts.tick(now=6000, force=True) == ["service:api"]  # the earlier alert still resolves


def test_the_site_of_a_sleeping_app_is_not_down(tmp_path):
    """An app asleep on purpose: its nginx site (no unit, backend port closed) is stopped too, and says nothing."""
    from types import SimpleNamespace

    from mas.models import Service, Status
    client, db, alerts, state, hooks, h = setup(tmp_path)
    db.create_app("clippy", name="clippy", repo="o/clippy", branch="main", type="python",
                  domain="clippy.example.com", port=7106, mode="managed")
    site = Service(id="clippy.example.com", name="clippy.example.com", status=Status.RUNNING, port=7106,
                   domains=["clippy.example.com"], nginx_files=["/etc/nginx/sites-enabled/mas-app-clippy.conf"])
    svcs = [site]
    alerts.scanner = SimpleNamespace(result=lambda: SimpleNamespace(services=svcs))
    assert alerts.tick(now=1000, force=True) == []
    db.set_setting("asleep:clippy", "1")
    svcs[0] = site.model_copy(update={"status": Status.STOPPED})
    assert alerts.tick(now=2000, force=True) == []  # asleep: no mail
    db.set_setting("asleep:clippy", None)
    assert alerts.tick(now=3000, force=True) == []
    assert alerts.tick(now=4000, force=True) == ["service:clippy.example.com"]  # stopped while awake: a real problem


def test_sign_in_from_a_new_device_is_announced(tmp_path):
    from fastapi.testclient import TestClient

    from mas import auth
    from mas.hostalerts import device_key
    client, db, alerts, state, hooks, h = setup(tmp_path)
    app = client.app
    body = {"username": "admin", "password": "correct horse battery"}
    firefox = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0"

    def login(ip, agent, user=body):
        r = TestClient(app, client=(ip, 1)).post("/api/login", json=user, headers={"User-Agent": agent})
        assert r.status_code == 200, r.text

    hooks.clear()
    h = {"x-csrf-token": client.post("/api/login", json=body).json()["csrf"]}  # setup's device: known
    assert hooks == []
    login("198.51.100.7", firefox)
    assert len(hooks) == 1 and "new sign-in for admin" in hooks[0][1]["text"]
    assert "198.51.100.7" in hooks[0][1]["text"] and "Firefox on Windows" in hooks[0][1]["text"]
    login("198.51.100.42", firefox.replace("133", "134"))  # same network, browser updated: the same device
    assert len(hooks) == 1

    # an editor is not announced; nor anyone when sign-in alerts are off
    db.create_user("ed", auth.hash_password("correct horse battery"), role="editor")
    ed = {"username": "ed", "password": "correct horse battery"}
    login("203.0.113.1", firefox, ed)
    login("192.0.2.1", firefox, ed)
    assert len(hooks) == 1
    r = client.put("/api/host-alerts", headers=h, json={"enabled": True, "emails": ["me@example.com"], "sign_ins": False})
    assert r.status_code == 200, r.text
    login("192.0.2.9", "curl/8.0")
    assert len(hooks) == 1 and client.get("/api/host-alerts").json()["sign_ins"] is False

    assert device_key("2001:db8:1:2::5", "x") == device_key("2001:db8:1:ffff::9", "x")
    assert device_key("10.0.0.1", "Chrome/1 Safari/1") != device_key("10.0.0.1", "Firefox/1")


def test_an_automatic_rollback_reaches_the_administrators(tmp_path):
    client, db, alerts, state, hooks, h = setup(tmp_path)
    client.app.state.deployer.on_watch(db.get_app("shop"), "it crashed and restarted 3 times after going live")
    assert any("shop rolled back on its own" in body["title"] and "restarted 3 times" in body["message"]
               for _, body in hooks)


def test_a_small_disk_with_little_room_left_is_announced_whatever_the_percent(tmp_path):
    client, db, alerts, state, hooks, h = setup(tmp_path)
    alerts.disk_usage = lambda path: Usage(20 * GB, 18.5 * GB, 1.5 * GB)  # 93%… and 1.5 GB
    assert any(k.startswith("disk:") for k in alerts.problems())
    alerts.disk_usage = lambda path: Usage(400 * GB, 330 * GB, 70 * GB)  # 83%, 70 GB: fine
    assert not any(k.startswith("disk:") for k in alerts.problems())
    alerts.disk_usage = lambda path: Usage(10 * GB, 7 * GB, 1.9 * GB)  # 70% of a big enough disk, under 2 GB
    assert any(k.startswith("disk:") for k in alerts.problems())


def test_health_says_when_nobody_would_be_told(tmp_path):
    import json

    from mas.health import check_alerts_off, disk_paths
    from mas.config import Config

    client, db, alerts, state, hooks, h = setup(tmp_path)
    assert check_alerts_off(db) == []
    client.put("/api/host-alerts", headers=h, json={"enabled": False, "emails": ["me@example.com"]})
    assert check_alerts_off(db)[0].title == "Nobody is told when the server needs attention"
    db.set_setting("hostalerts", json.dumps({"enabled": True, "emails": []}))
    assert check_alerts_off(db)  # on, but to nobody
    paths = disk_paths(Config())
    assert "/var/lib/docker" in paths and "/srv/mas/stacks" in paths and "/var/lib/mas" in paths
