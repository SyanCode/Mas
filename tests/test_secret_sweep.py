"""Every GET route, called as a read-only account and with read / write API tokens, never returns a planted secret.

A new route that hands out app variables, the SMTP password, the GitLab token or the signup code to who may not see
them fails here, whatever its path (the administrator still sees what is meant for them)."""

from __future__ import annotations

import json
import re

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth, gitlab
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.envcrypt import encrypt_env, load_fernet
from mas.host import FixtureHost
from mas.notify import Notifier

SECRET = "PlAnTeDsEcReT"
PASSWORD = "correct horse battery"
ADMIN_ONLY = {"/api/apps/web/env", "/api/signup/settings"}  # where the administrator reads them, on purpose


@pytest.fixture
def planted(tmp_path, monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # a route that reaches out fails at once
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    uid = db.create_user("admin", auth.hash_password(PASSWORD))
    db.create_user("viewer", auth.hash_password(PASSWORD), role="viewer")
    config = Config(cookie_secure=False)
    app = create_app(host, config, db, background=False)
    fernet = load_fernet(host, config.secret_key_path)
    db.create_app("web", name="web", repo="acme/web", branch="main", installation_id=1, domain="web.example.com",
                  type="nextjs", port=7100,
                  env=encrypt_env(fernet, {"API_KEY": SECRET + "1", "DATABASE_URL": f"postgres://u:{SECRET}2@db/x"}))
    notifier = Notifier(db, host, config)
    db.set_setting("smtp", json.dumps({"host": "smtp.example.com", "port": 587, "security": "starttls", "user": "u",
                                       "from": "a@example.com", "password": notifier._seal(SECRET + "3")}))
    db.set_setting(gitlab.S_URL, "https://gitlab.example.com")
    db.set_setting(gitlab.S_TOKEN, fernet.encrypt((SECRET + "4").encode()).decode())
    db.set_setting("signup_code", SECRET + "5")
    rid = db.create_release("web", "push", "admin", "a" * 40)
    db.update_release(rid, status="failed")
    return app, db, uid, rid


def login(app, username):
    client = TestClient(app)
    assert client.post("/api/login", json={"username": username, "password": PASSWORD}).status_code == 200
    return client


def test_no_get_route_hands_a_secret_to_viewers_or_tokens(planted):
    app, db, uid, rid = planted
    tokens = {}
    for scope in ("read", "write"):
        token = auth.new_api_token()
        db.create_api_token(scope, auth.hash_token(token), uid, scope, None)
        tokens[scope] = {"Authorization": f"Bearer {token}"}
    admin = login(app, "admin")
    callers = {"viewer": (login(app, "viewer"), {}), "read token": (TestClient(app), tokens["read"]),
               "write token": (TestClient(app), tokens["write"])}
    service = admin.get("/api/services").json()["services"][0]["id"]
    values = {"app_id": "web", "site_id": "web", "release_id": str(rid), "service_id": service}
    leaks, admin_sees, called = [], set(), 0
    for route in app.routes:
        if "GET" not in getattr(route, "methods", set()) or not route.path.startswith("/api/"):
            continue
        path = re.sub(r"{([^}:]+)(?::path)?}", lambda m: values.get(m.group(1), "x"), route.path)
        for who, (client, headers) in callers.items():
            response = client.get(path, headers=headers)
            called += 1
            if SECRET.lower() in response.text.lower():
                leaks.append(f"{who}: GET {path} ({response.status_code})")
        if SECRET.lower() in admin.get(path).text.lower():
            admin_sees.add(path)
    assert called > 300  # the sweep did reach the routes
    assert leaks == []
    assert admin_sees == ADMIN_ONLY  # the planted secrets are real: the administrator's own pages show them
