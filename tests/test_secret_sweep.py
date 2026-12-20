"""Every GET route, called as a read-only account and with read / write API tokens, never returns a planted secret.

A new route that hands a read-only account or an API token app and service variables, a generated service or mailbox password,
the SMTP password, the GitLab token, the S3 secret or recovery key of the remote backups, the Supabase keys and passwords, or the signup code fails
here, whatever its path. The administrator's own pages must still show them: the planted secrets are real."""

from __future__ import annotations

import json
import re

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth, gitlab, sealedfile
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.envcrypt import encrypt_env, load_fernet
from mas.host import FixtureHost
from mas.notify import Notifier

SECRET = "PlAnTeDsEcReT"
PASSWORD = "correct horse battery"
# where the administrator reads them, on purpose: app and service variables, a service's options, the signup code
ADMIN_ONLY = {"/api/apps", "/api/apps/box", "/api/apps/box/stack", "/api/apps/mail/env", "/api/apps/mail/stack",
              "/api/apps/mc/env", "/api/apps/web/env", "/api/signup/settings", "/api/supabase/credentials"}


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
    recovery_key = sealedfile.new_key()
    db.set_setting("selfbackup:remote", json.dumps({  # the remote copy: S3 secret and the recovery key
        "endpoint": "https://s3.example.com", "bucket": "b", "access_key": "AK", "enabled": True,
        "secret_sealed": notifier._seal(SECRET + "6"), "key_sealed": notifier._seal(recovery_key)}))
    db.save_supabase("supabase", status="running", dir="/srv/mas/supabase",  # the keys of every site's data
                     ports=json.dumps({"kong_http": 8000, "postgres": 5432}),
                     secrets=encrypt_env(fernet, {"ANON_KEY": SECRET + "a", "SERVICE_ROLE_KEY": SECRET + "b",
                                                  "POSTGRES_PASSWORD": SECRET + "c", "JWT_SECRET": SECRET + "d",
                                                  "DASHBOARD_USERNAME": "supabase",
                                                  "DASHBOARD_PASSWORD": SECRET + "e"}))
    rid = db.create_release("web", "push", "admin", "a" * 40)
    db.update_release(rid, status="failed")
    # ready-made services: a free-form variable, and a password Mas generates
    deployer = app.state.deployer
    deployer.enqueue = lambda app_id, trigger, actor, sha=None, rollback_to=None: db.create_release(
        app_id, trigger, actor, sha)
    admin = login(app, "admin")
    csrf = {"X-CSRF-Token": admin.get("/api/session").json()["csrf"]}
    for body in ({"template": "custom", "id": "box", "options": {"image": "nginx:alpine", "web_port": 80,
                                                              "env": f"DB_PASSWORD={SECRET}8"}},
                 {"template": "minecraft", "id": "mc", "options": {"eula": True}, "ports": {"game": 25565}},
                 {"template": "mail", "id": "mail", "domain": "mail.example.com",
                  "options": {"mail_domain": "example.com", "mailbox": "contact"}}):
        response = admin.post("/api/stacks", json=body, headers=csrf)
        assert response.status_code == 200, response.text
    stacks = app.state.stacks
    generated = sorted(v for name in ("mc", "mail") for v in stacks.secret_values(db.get_app(name)) if len(v) >= 12)
    assert len(generated) >= 2  # the RCON password, the mailbox password
    generated.append(recovery_key.removeprefix("masbk1-"))
    return app, db, uid, rid, generated


def login(app, username):
    client = TestClient(app)
    assert client.post("/api/login", json={"username": username, "password": PASSWORD}).status_code == 200
    return client


def test_no_get_route_hands_a_secret_to_viewers_or_tokens(planted):
    app, db, uid, rid, generated = planted
    needles = [SECRET.lower(), *(g.lower() for g in generated)]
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
    variants = [values, *({**values, "app_id": name, "site_id": name} for name in ("box", "mc", "mail"))]
    leaks, admin_sees, called = [], set(), 0
    for route in app.routes:
        if "GET" not in getattr(route, "methods", set()) or not route.path.startswith("/api/"):
            continue
        paths = {re.sub(r"{([^}:]+)(?::path)?}", lambda m, v=v: v.get(m.group(1), "x"), route.path) for v in variants}
        for path in sorted(paths):
            for who, (client, headers) in callers.items():
                response = client.get(path, headers=headers)
                called += 1
                if any(n in response.text.lower() for n in needles):
                    leaks.append(f"{who}: GET {path} ({response.status_code})")
            if any(n in admin.get(path).text.lower() for n in needles):
                admin_sees.add(path)
    assert called > 300  # the sweep did reach the routes
    assert leaks == []
    assert admin_sees == ADMIN_ONLY  # the planted secrets are real, and no other page shows them
