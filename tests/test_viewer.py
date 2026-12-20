"""The read-only role: the whole dashboard to look at, nothing to change, no secret."""

from __future__ import annotations

from fastapi.testclient import TestClient

from mas import auth
from tests.test_api import PASSWORD, env, login  # noqa: F401 - the env fixture


def viewer_client(client, db):
    db.create_user("eve", auth.hash_password(PASSWORD), role="viewer")
    other = TestClient(client.app)
    r = other.post("/api/login", json={"username": "eve", "password": PASSWORD})
    assert r.status_code == 200 and r.json()["role"] == "viewer"
    return other, {"X-CSRF-Token": r.json()["csrf"]}


def test_viewer_reads_everything_but_changes_nothing(env):  # noqa: F811
    client, db, uid, _ = env
    other, h = viewer_client(client, db)
    assert other.get("/api/services").status_code == 200
    assert other.get("/api/history").status_code == 200
    for method, path in (("post", "/api/scan"), ("post", "/api/apps"), ("delete", "/api/apps/x")):
        r = other.request(method.upper(), path, headers=h, json={})
        assert r.status_code == 403 and r.json()["detail"] == "read-only account", (path, r.text)


def test_viewer_never_reaches_accounts_or_secrets(env):  # noqa: F811
    client, db, uid, _ = env
    other, h = viewer_client(client, db)
    for path in ("/api/users", "/api/invites", "/api/tokens", "/api/supabase/credentials", "/api/apps/x/env",
                 "/api/mcp", "/api/host-alerts"):
        assert other.get(path).status_code == 403, path


def test_viewer_cannot_use_the_cms_of_sites_nor_become_admin(env):  # noqa: F811
    client, db, uid, _ = env
    db.create_app("shop", name="Shop", repo="acme/shop", branch="main", type="static", domain="shop.example.com")
    other, h = viewer_client(client, db)
    assert other.get("/api/cms/sites/shop/entries").status_code in (403, 404)
    # an administrator creates and promotes accounts from the dashboard
    csrf = login(client)
    r = client.post("/api/users", headers={"X-CSRF-Token": csrf}, json={"username": "bob", "role": "viewer"})
    assert r.status_code == 200 and r.json()["role"] == "viewer"
    assert client.post("/api/users", headers={"X-CSRF-Token": csrf}, json={"username": "rob", "role": "admin"}).status_code == 400
    assert other.post("/api/users", headers=h, json={"username": "x", "role": "viewer"}).status_code == 403


def test_cli_creates_a_viewer_and_refuses_unknown_roles(tmp_path):
    import server
    from typer.testing import CliRunner

    from mas.cli import app
    from mas.db import Database

    fixture = server.build(tmp_path / "srv")
    base = ["--fixture", str(fixture), "--db", str(tmp_path / "mas.db")]
    run = CliRunner()
    ok = run.invoke(app, [*base, "user", "create", "eve", "--role", "viewer", "--no-2fa"],
                    input=f"{PASSWORD}\n{PASSWORD}\n")
    assert ok.exit_code == 0, ok.output
    assert Database(tmp_path / "mas.db").get_user("eve")["role"] == "viewer"
    bad = run.invoke(app, [*base, "user", "create", "mallory", "--role", "editor", "--no-2fa"],
                     input=f"{PASSWORD}\n{PASSWORD}\n")
    assert bad.exit_code != 0 and Database(tmp_path / "mas.db").get_user("mallory") is None


def test_service_logs_never_show_a_secret_to_a_viewer_or_a_token(env):  # noqa: F811
    from mas.envcrypt import encrypt_env, load_fernet

    client, db, uid, host = env
    deployer = client.app.state.deployer
    fernet = load_fernet(host, deployer.config.secret_key_path)
    db.create_app("shop", name="Shop", repo="acme/shop", branch="main", type="node", port=7300, mode="managed",
                  env=encrypt_env(fernet, {"STRIPE_KEY": "sk_live_abcdef123456", "MODE": "production"}))
    printed = "2026-12-20T03:00:00 api[1]: starting with sk_live_abcdef123456 in production, DB_PASSWORD=hunter2hunter2"
    host._commands = {"journalctl *": {"output": printed}, **host._commands}
    login(client)
    admin = client.get("/api/services/api.example.com/logs").json()
    assert "sk_live_abcdef123456" in str(admin)  # the administrator reads them as they are
    client.cookies.clear()

    other, _ = viewer_client(client, db)
    plain = auth.new_api_token()
    db.create_api_token("ro", auth.hash_token(plain), uid, "read", None)
    token = TestClient(client.app, headers={"Authorization": f"Bearer {plain}"})
    for who in (other, token):
        text = str(who.get("/api/services/api.example.com/logs").json())
        assert "sk_live_abcdef123456" not in text and "hunter2hunter2" not in text, text
        assert "production" in text  # plain words stay readable


def test_a_viewer_or_a_token_sees_no_editor_account(env):  # noqa: F811
    client, db, uid, _ = env
    db.create_app("shop", name="Shop", repo="acme/shop", branch="main", type="static", domain="shop.example.com")
    db.create_user("ed", auth.hash_password(PASSWORD), role="editor")
    login(client)
    assert any(e["username"] == "ed" for e in client.get("/api/apps/shop/cms").json()["editors"])
    client.cookies.clear()
    other, _ = viewer_client(client, db)
    assert other.get("/api/apps/shop/cms").json()["editors"] == []
