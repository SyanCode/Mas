"""Release logs: the administrator reads them as written; read-only accounts and API tokens get them masked."""

from __future__ import annotations

import server
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost
from mas.redact import MARKER

PASSWORD = "correct horse battery"
LOG = ("12:00:00 $ npm run build\n"
       "12:00:01 curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwx' https://api.example.com\n"
       "12:00:02 -----BEGIN RSA PRIVATE KEY-----\n"
       "12:00:02 MIIEowIBAAKCAQEAsecretbody\n"
       "12:00:02 -----END RSA PRIVATE KEY-----\n"
       "12:00:03 done\n")


def setup(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    uid = db.create_user("admin", auth.hash_password(PASSWORD))
    db.create_user("viewer", auth.hash_password(PASSWORD), role="viewer")
    config = Config(cookie_secure=False)
    app = create_app(host, config, db, background=False)
    db.create_app("web", name="web", repo="acme/web", branch="main", installation_id=1, domain="web.example.com",
                  type="nextjs", port=7100)
    rid = db.create_release("web", "push", "admin", "a" * 40)
    return app, db, uid, rid


def client_for(app, username):
    c = TestClient(app)
    assert c.post("/api/login", json={"username": username, "password": PASSWORD}).status_code == 200
    return c


def test_release_log_is_masked_for_viewers_and_tokens(tmp_path, monkeypatch):
    app, db, uid, rid = setup(tmp_path)
    log = tmp_path / "release.log"
    log.write_text(LOG)
    from mas.deploy import Deployer
    monkeypatch.setattr(Deployer, "log_path", lambda self, app_id, release_id: log)
    url = f"/api/apps/web/releases/{rid}/log"
    assert client_for(app, "admin").get(url).text == LOG
    token = auth.new_api_token()
    db.create_api_token("t", auth.hash_token(token), uid, "read", None)
    for c, h in ((client_for(app, "viewer"), {}), (TestClient(app), {"Authorization": f"Bearer {token}"})):
        text = c.get(url, headers=h).text
        assert "abcdefghijklmnopqrstuvwx" not in text and "secretbody" not in text and MARKER in text
        assert "npm run build" in text and "done" in text


def test_release_stream_hides_the_lines_of_a_private_key(tmp_path, monkeypatch):
    app, db, uid, rid = setup(tmp_path)
    log = tmp_path / "release.log"
    log.write_text(LOG)
    from mas.deploy import Deployer
    monkeypatch.setattr(Deployer, "log_path", lambda self, app_id, release_id: log)
    monkeypatch.setattr(db, "get_release", lambda release_id, _g=db.get_release: {**_g(release_id), "status": "failed"})
    text = client_for(app, "viewer").get(f"/api/apps/web/releases/{rid}/stream").text
    assert "secretbody" not in text and "abcdefghijklmnopqrstuvwx" not in text and "event: end" in text
    assert "secretbody" in client_for(app, "admin").get(f"/api/apps/web/releases/{rid}/stream").text
