"""The watch after a deploy, seen from the dashboard: its switch, and how long an app stays watched."""

from __future__ import annotations

import json
import time

from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import Host

PASSWORD = "correct horse battery"


def test_the_switch_and_the_time_left(tmp_path):
    host = Host(tmp_path / "root")
    db = Database(tmp_path / "var" / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(host, Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key"), db, background=False)
    client = TestClient(app)
    h = {"X-CSRF-Token": client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]}

    assert client.get("/api/deploy-watch").json() == {"enabled": True, "minutes": 10}
    db.create_app("web", name="web", repo="acme/web", branch="main", type="node", port=7100)
    rid = db.create_release("web", "manual", "admin")
    db.update_app("web", current_release=rid)
    until = time.time() + 300
    db.set_setting("deploy:watch", json.dumps({"web": {"release": rid, "previous": 1, "until": until, "restarts": 0, "fails": 0}}))
    assert client.get("/api/apps/web").json()["watch_until"] == until

    r = client.put("/api/deploy-watch", json={"enabled": False}, headers=h)
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert db.get_setting("deploy:watch:off") == "1"
    assert client.get("/api/apps/web").json()["watch_until"] is None  # the apps watched now are let go too
    assert client.put("/api/deploy-watch", json={"enabled": True}, headers=h).json()["enabled"] is True
