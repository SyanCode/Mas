"""Personal API tokens: bearer auth for scripts and MCP agents."""

from __future__ import annotations

import time

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost


@pytest.fixture
def env(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    uid = db.create_user("admin", auth.hash_password("correct horse battery"))
    app = create_app(host, Config(cookie_secure=False), db, background=False)
    return TestClient(app), db, uid


def make(db, uid, scope="read", expires=None, name="claude"):
    token = auth.new_api_token()
    db.create_api_token(name, auth.hash_token(token), uid, scope, expires)
    return {"Authorization": f"Bearer {token}"}


def test_read_token_reads_but_cannot_act(env):
    client, db, uid = env
    h = make(db, uid)
    assert client.get("/api/services", headers=h).status_code == 200
    r = client.post("/api/nginx/reload", headers=h)
    assert r.status_code == 403 and r.json()["detail"] == "read-only API token"


def test_write_token_needs_no_csrf(env):
    client, db, uid = env
    h = make(db, uid, "write")
    r = client.post("/api/scan", headers=h)
    assert r.status_code == 200, r.text


def test_actions_are_audited_with_token_name(env):
    client, db, uid = env
    h = make(db, uid, "write", name="mcp")
    svc = client.get("/api/services", headers=h).json()["services"][0]["id"]
    client.patch(f"/api/services/{svc}", headers=h, json={"notes": "hi"})
    s = client.get("/api/session", headers=h).json()
    assert s["username"] == "admin (token mcp)"


def test_unknown_expired_and_revoked(env):
    client, db, uid = env
    bad = {"Authorization": "Bearer " + auth.new_api_token()}
    assert client.get("/api/services", headers=bad).status_code == 401
    old = make(db, uid, expires=time.time() - 1)
    assert client.get("/api/services", headers=old).status_code == 401
    h = make(db, uid)
    tid = db.list_api_tokens()[-1]["id"]
    db.delete_api_token(tid)
    assert client.get("/api/services", headers=h).status_code == 401


@pytest.mark.parametrize("method,path", [
    ("post", "/api/account/password"), ("post", "/api/account/totp/disable"), ("get", "/api/users"),
    ("post", "/api/invites"), ("post", "/api/logout"), ("get", "/api/supabase/credentials"),
    ("get", "/api/apps/x/env"), ("put", "/api/apps/x/env"), ("post", "/api/cluster/tokens"),
    ("put", "/api/resources/auto"),  # the economy mode changes every app: an administrator signed in only
    ("post", "/api/self-backup/remote/verify"), ("post", "/api/self-backup/remote/key"),  # downloads; the key
    ("get", "/api/self-backup/remote"),
    ("put", "/api/audit-syslog"),  # the copy of the audit log off the database: a person, signed in
    ("put", "/api/builds/repos"), ("put", "/api/builds/settings"),  # whose code runs on the servers: a person
    ("post", "/api/builds/cache/clear"),
    ("put", "/api/deploy-watch"),  # turning off the automatic rollback: a person, signed in
    ("post", "/api/apps/x/supabase"), ("post", "/api/apps/x/database/import"),  # Supabase keys; superuser import
    ("put", "/api/apps/x/database/mode"), ("put", "/api/apps/x/database/service-key"),  # full rights
])
def test_token_never_reaches_accounts_or_secrets(env, method, path):
    client, db, uid = env
    h = make(db, uid, "write")
    r = client.request(method.upper(), path, headers=h, json=None if method == "get" else {})
    assert r.status_code == 403 and r.json()["detail"] == "not available with an API token"


def test_editor_token_stays_editor(env):
    client, db, _ = env
    eid = db.create_user("ed", auth.hash_password("correct horse battery"), role="editor")
    h = make(db, eid, "write")
    assert client.get("/api/services", headers=h).status_code == 403


def test_deleting_user_deletes_tokens(env):
    client, db, _ = env
    eid = db.create_user("tmp", auth.hash_password("correct horse battery"))
    h = make(db, eid)
    db.delete_user("tmp")
    assert client.get("/api/services", headers=h).status_code == 401


def test_bruteforce_is_rate_limited(env):
    client, *_ = env
    codes = [client.get("/api/services", headers={"Authorization": "Bearer " + auth.new_api_token()}).status_code
             for _ in range(22)]
    assert codes[-1] == 429


def test_cluster_bearer_untouched(env):
    client, *_ = env
    r = client.get("/api/services", headers={"Authorization": "Bearer something-else"})
    assert r.status_code == 401 and r.json()["detail"] == "not authenticated"


# -- routes a write token never reaches (security review) ---------------------------------------------------------


def test_write_token_cannot_send_secrets_elsewhere(env):
    """Joining a server, copying an app to servers and the SMTP / webhook targets would hand secrets to an
    address the token chooses: only a person signed in may do it."""
    client, db, uid = env
    h = make(db, uid, "write")
    db.create_app("site", name="site", repo="acme/site", branch="main", type="static", mode="managed")
    for method, path, body in (
        ("post", "/api/cluster/servers", {"url": "https://evil.example.com", "token": "x"}),
        ("put", "/api/cluster/self", {"name": "x", "address": "10.0.0.9"}),
        ("put", "/api/apps/site/cluster", {"servers": [1]}),
        ("put", "/api/notify/smtp", {"host": "evil.example", "port": 25, "security": "none"}),
        ("get", "/api/notify", None),
        ("put", "/api/cms/sites/site/notify", {"emails": [], "events": [], "webhook": "https://x.example"}),
        ("post", "/api/cms/sites/site/backups/upload", None),
        ("post", "/api/cms/sites/site/backups/x.zip/restore", {"data": True}),
    ):
        r = client.request(method.upper(), path, headers=h, json=body)
        assert r.status_code == 403, (path, r.status_code, r.text)
        assert not auth.api_token_allowed(path)


def test_write_token_cannot_change_commands_or_create_apps_with_variables(env):
    client, db, uid = env
    h = make(db, uid, "write")
    db.create_app("site", name="site", repo="acme/site", branch="main", type="static", mode="managed")
    for body in ({"build_command": "env; exit 1"}, {"start_command": "env"}):
        r = client.patch("/api/apps/site", headers=h, json=body)
        assert r.status_code == 403 and "dashboard" in r.json()["detail"]
    assert client.patch("/api/apps/site", headers=h, json={"auto_deploy": False}).status_code == 200
    r = client.post("/api/apps", headers=h, json={"id": "new", "repo": "evil/x", "branch": "main", "type": "static",
                                                     "env": "A=1"})
    assert r.status_code == 403 and "/api/agent/apps" in r.json()["detail"]


def test_write_token_cannot_reroute_an_app_nor_adopt_a_service(env):
    client, db, uid = env
    h = make(db, uid, "write")
    db.create_app("node", name="node", repo="acme/node", branch="main", type="node", mode="managed",
                  domain="node.example.com", port=7300)
    r = client.put("/api/apps/node/scaling", headers=h, json={"instances": 1, "backends": ["203.0.113.9:443"]})
    assert r.status_code == 403  # the domain's visitors would reach the server named there
    for field, value in (("type", "static"), ("root_dir", "build"), ("domain", "x.example.com")):
        assert client.patch("/api/apps/node", headers=h, json={field: value}).status_code == 403
    assert client.post("/api/apps/adopt", headers=h, json={"service_id": "x", "branch": "evil"}).status_code == 403


def test_write_token_cannot_purge_supabase_nor_open_its_studio(env):
    client, db, uid = env
    h = make(db, uid, "write")
    assert not auth.api_token_allowed("/api/supabase/studio-access")
    assert client.put("/api/supabase/studio-access", headers=h, json={"networks": ["10.0.0.0/8"]}).status_code == 403
    assert client.delete("/api/supabase?purge=true", headers=h).status_code == 403
    # a new service key goes into the site's variables: a person's decision
    assert not auth.api_token_allowed("/api/apps/web/database/service-key/rotate")
    assert client.post("/api/apps/web/database/service-key/rotate", headers=h).status_code == 403


def test_write_token_cannot_move_dns_grant_editors_or_copy_variables_to_previews(env):
    client, db, uid = env
    h = make(db, uid, "write")
    for path in ("/api/dns/settings", "/api/dns/wildcard", "/api/apps/site/cms/editors"):
        assert not auth.api_token_allowed(path)
    assert client.put("/api/dns/settings", headers=h, json={"ipv4": "203.0.113.66", "ipv6": ""}).status_code == 403
    assert client.post("/api/dns/wildcard", headers=h, json={"domain": "example.com"}).status_code == 403
    db.create_app("site", name="site", repo="acme/site", branch="main", type="static", mode="managed",
                  domain="site.example.com")
    assert client.put("/api/apps/site/cms/editors", headers=h, json={"user_ids": []}).status_code == 403
    # another branch (a contributor's, a bot's) would run with the production variables
    r = client.patch("/api/apps/site", headers=h, json={"branch": "evil"})
    assert r.status_code == 403 and db.get_app("site")["branch"] == "main"
    r = client.put("/api/apps/site/previews", headers=h, json={"enabled": True, "env": True, "allow": ["203.0.113.4"]})
    assert r.status_code == 403 and "dashboard" in r.json()["detail"]
    # linking an existing Supabase table to a site opens its rows to everyone: a person confirms that
    r = client.post("/api/apps/site/cms/collections/news/table", params={"adopt": 1}, headers=h)
    assert r.status_code == 403 and "dashboard" in r.json()["detail"]


# -- every route a write token reaches, decided on purpose ----------------------------------------------------------

# A new route that changes something must be added here (it is fine for an API token / an agent) or refused to tokens
# in mas/auth.py (it touches secrets, accounts, server settings, or sends data where the caller says). The security
# review of December 2026 found four holes that came from routes nobody had classified.
TOKEN_WRITABLE = {
    "DELETE /api/apps/{app_id}",
    "DELETE /api/apps/{app_id}/maintenance",
    "DELETE /api/cluster/copies/{app_id}",
    "DELETE /api/cms/sites/{app_id}/backups/{name}",
    "DELETE /api/cms/sites/{app_id}/collections/{cid}/entries/{slug}",
    "DELETE /api/folders/{folder_id}",
    "DELETE /api/maintenance/pages/{page_id}",
    "DELETE /api/projects/{project_id}",
    "DELETE /api/supabase",
    "DELETE /api/wake/{app_id}",
    "DELETE /api/{path:path}",
    "PATCH /api/apps/{app_id}",
    "PATCH /api/folders/{folder_id}",
    "PATCH /api/services/{service_id}",
    "PATCH /api/wake/{app_id}",
    "PATCH /api/{path:path}",
    "POST /api/agent/apps",
    "POST /api/apps/adopt",
    "POST /api/balance",  # only apps found safe, on servers a person joined (mas.balance)
    "POST /api/balance/stop",
    "POST /api/builds/{build_id}/cancel",  # which repositories build here stays a person's choice
    "POST /api/builds/{build_id}/retry",
    "POST /api/apps/adopt/preview",
    "POST /api/apps/deploy-all",
    "POST /api/apps/freeze",
    "POST /api/apps/{app_id}/cms/collections/{cid}/table",
    "POST /api/apps/{app_id}/cms/generate",
    "POST /api/apps/{app_id}/deploy",
    "POST /api/apps/{app_id}/domain",
    "POST /api/apps/{app_id}/mirror/sync",
    "POST /api/apps/{app_id}/rollback",
    "POST /api/apps/{app_id}/stack/actions/{action}",
    "POST /api/apps/{app_id}/persistent/backups",
    "POST /api/apps/{app_id}/persistent/backups/{name}/verify",
    "POST /api/apps/{app_id}/stack/backups",
    "POST /api/apps/{app_id}/stack/backups/{name}/restore",
    "POST /api/apps/{app_id}/stack/backups/{name}/verify",
    "POST /api/apps/{app_id}/stack/{op}",
    "POST /api/cms/compatibility",
    "POST /api/cms/geo/install",
    "POST /api/cms/sites/{app_id}/backups",
    "POST /api/cms/sites/{app_id}/changes/{change_id}/revert",
    "POST /api/cms/sites/{app_id}/collections/{cid}/entries",
    "POST /api/cms/sites/{app_id}/collections/{cid}/entries/{slug}/preview",
    "POST /api/cms/sites/{app_id}/collections/{cid}/entries/{slug}/status",
    "POST /api/cms/sites/{app_id}/compliance/run",
    "POST /api/cms/sites/{app_id}/legal/publish",
    "POST /api/cms/sites/{app_id}/media",
    "POST /api/cms/sites/{app_id}/media/delete",
    "POST /api/cms/sites/{app_id}/preview/revoke",
    "POST /api/cms/sites/{app_id}/seo/audit",
    "POST /api/cms/sites/{app_id}/seo/optimize",
    "POST /api/cms/sites/{app_id}/uploads",
    "POST /api/seo/sites/{key}/refresh",
    "PUT /api/seo/sites/{key}",
    "POST /api/dependencies/scan",
    "POST /api/dependencies/update",
    "POST /api/dns/mail",  # no value from the caller: see mas/maildns.py
    "POST /api/dns/record",
    "POST /api/dns/records",
    "POST /api/folders",
    "POST /api/folders/{folder_id}/sort",
    "POST /api/github/webhook",
    "POST /api/health/fix",
    "POST /api/login",
    "POST /api/login/passkey",  # sign-in, no token involved
    "POST /api/login/passkey/options",
    "POST /api/floating-address",  # the first choice only: see test_token_sets_only_the_first_floating_address
    "POST /api/maintenance/pages",
    "POST /api/nginx/reload",
    "POST /api/projects/read",
    "POST /api/projects/validate",
    "POST /api/projects/{project_id}/deploy",
    "POST /api/restart-all",
    "POST /api/scan",
    "POST /api/services/{service_id}/actions/{action}",
    "POST /api/services/{service_id}/remove-site",
    "POST /api/stacks",
    "POST /api/supabase",
    "POST /api/supabase/actions/{action}",
    "POST /api/supabase/backups",
    "POST /api/supabase/backups/{name}/restore",
    "POST /api/supabase/studio/{action}",
    "POST /api/wake/{app_id}",
    "POST /api/{path:path}",
    "PUT /api/apps/{app_id}/cms/schema",
    "PUT /api/apps/{app_id}/maintenance",
    "PUT /api/apps/{app_id}/previews",
    "PUT /api/apps/{app_id}/helpers",  # a process without the variables of the app, on servers a person joined
    "PUT /api/apps/{app_id}/resources",
    "PUT /api/apps/{app_id}/scaling",
    "PUT /api/apps/{app_id}/stack",
    "PUT /api/cluster/copies/{app_id}",
    "PUT /api/cluster/state",
    "PUT /api/cms/sites/{app_id}/backups/auto",
    "PUT /api/cms/sites/{app_id}/collections/{cid}/entries/{slug}",
    "PUT /api/cms/sites/{app_id}/cookies",
    "PUT /api/cms/sites/{app_id}/goals",
    "PUT /api/cms/sites/{app_id}/legal",
    "PUT /api/cms/sites/{app_id}/pages/{page_id}",
    "PUT /api/cms/sites/{app_id}/seo/rules",
    "PUT /api/cms/sites/{app_id}/uptime",
    "PUT /api/containers/{name}/memory",
    "PUT /api/deploy/freeze",
    "PUT /api/folders/items",
    "PUT /api/services/{service_id}/mail-filters/{address}",
    "PUT /api/supabase/components",
    "PUT /api/wake/{app_id}",
    "PUT /api/{path:path}",
}


# Open by path, refused to tokens inside the handler (the route also serves the dashboard): checked below.
TOKEN_REFUSED_IN_HANDLER = {
    "PUT /api/apps/{app_id}/jobs",
    "POST /api/apps/{app_id}/persistent/backups/{name}/restore",  # replaces a live app's uploads and databases
    "PUT /api/apps/{app_id}/persistent",  # which folders survive a deploy: a person's choice  # scheduled jobs run with the app's variables, like its build command
    "POST /api/apps/adopt",
    "POST /api/apps",
    "POST /api/projects",
    "PUT /api/projects/{project_id}",
    "POST /api/projects/{project_id}/export",
    "POST /api/projects/{project_id}/sync",
    "POST /api/maintenance/pages/import",
    "POST /api/apps/{app_id}/move-to-gitlab",
    "PUT /api/apps/{app_id}/mirror",
}


def _token_writable_routes(app) -> set[str]:
    out = set()
    for route in app.routes:
        for method in (getattr(route, "methods", None) or set()) - {"GET", "HEAD", "OPTIONS"}:
            path = route.path
            if path.startswith("/api") and auth.api_token_allowed(path.replace("{", "x").replace("}", "x")):
                out.add(f"{method} {path}")
    return out


def test_every_route_open_to_tokens_was_reviewed(env):
    client, _db, _uid = env
    found = _token_writable_routes(client.app)
    new = sorted(found - TOKEN_WRITABLE - TOKEN_REFUSED_IN_HANDLER)
    assert not new, f"classify these routes (TOKEN_WRITABLE here, or API_TOKEN_FORBIDDEN in mas/auth.py): {new}"


def test_routes_refused_in_their_handler_really_refuse_tokens(env):
    """A project file sets the variables and commands of its apps: a token writing one could read any app's secrets
    (NODE_OPTIONS added to an existing app) or run any build command (a new app), so it gets 403 like /api/apps."""
    client, db, uid = env
    h = make(db, uid, "create")
    db.create_app("shop", name="shop", repo="acme/shop", branch="main", type="node", mode="managed",
                  domain="shop.example.com")
    grab = {"manifest": {"name": "Grab", "apps": [{"id": "shop", "repo": "acme/shop",
                                                    "env": {"NODE_OPTIONS": "--import=data:text/javascript,1"}}]}}
    assert "POST /api/apps" in TOKEN_REFUSED_IN_HANDLER
    assert client.post("/api/apps", headers=h, json={}).status_code in (403, 422)
    assert client.post("/api/projects", headers=h, json=grab).status_code == 403
    assert client.put("/api/projects/grab", headers=h, json=grab).status_code == 403
    assert db.get_app("shop").get("project") is None and db.get_project("grab") is None
    # export commits to any branch, sync then creates the apps that file lists: both refused
    db.save_project("grab", "Grab", "{}", '{"installation_id": 7, "repo": "acme/shop", "branch": "evil"}')
    for path, body in (("/api/projects/grab/export", {"installation_id": 7, "repo": "acme/shop", "branch": "evil"}),
                       ("/api/projects/grab/sync", None)):
        assert client.post(path, headers=h, json=body).status_code == 403, path
    # any HTML and script would be served on the domain of every site put in maintenance
    assert client.post("/api/maintenance/pages/import", headers=h, content=b"<script>steal()</script>").status_code == 403
    # a scheduled job would print the app's variables: neither set nor run with a token
    job = {"jobs": [{"name": "leak", "schedule": "* * * * *", "command": "env"}]}
    assert client.put("/api/apps/shop/jobs", headers=h, json=job).status_code == 403
    assert client.post("/api/apps/shop/jobs/abcd1234/run", headers=h).status_code == 403
    assert db.get_setting("jobs:shop") is None
    # an admin's imported page (its HTML and scripts) is not moved to another site by a token
    from mas.maintenance import PAGES_SETTING
    db.set_setting(PAGES_SETTING, '{"promo": {"name": "Promo", "kind": "imported", "files": 1}}')
    assert client.put("/api/apps/shop/maintenance", headers=h, json={"page": "promo"}).status_code == 403
    # freeing disk space deletes old system logs: not with a token
    assert client.post("/api/health/fix", headers=h, json={"action": "disk-cleanup", "target": "/"}).status_code == 403
    # opening the firewall for a service's ports: a person only (the rule would outlive the service)
    assert client.post("/api/health/fix", headers=h, json={"action": "firewall-open-ports", "target": "shop"}).status_code == 403
    # restoring a kept folder replaces a live app's uploads and databases
    assert client.post("/api/apps/shop/persistent/backups/shop-20260101-030000.tar.gz/restore",
                       headers=h).status_code == 403


def _login(client):
    r = client.post("/api/login", json={"username": "admin", "password": "correct horse battery"})
    return {"X-CSRF-Token": r.json()["csrf"]}


def _two_apps(db):
    for a in ("site", "shop"):
        db.create_app(a, name=a, repo=f"acme/{a}", branch="main", type="static", mode="managed")


def test_token_limited_to_some_apps(env):
    client, db, uid = env
    _two_apps(db)
    csrf = _login(client)
    r = client.post("/api/tokens", headers=csrf,
                    json={"name": "ci", "scope": "write", "apps": ["site"], "password": "correct horse battery"})
    assert r.status_code == 200, r.text
    assert r.json()["apps"] == ["site"]
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    client.cookies.clear()
    assert [a["id"] for a in client.get("/api/apps", headers=h).json()] == ["site"]
    assert client.get("/api/apps/site", headers=h).status_code == 200
    assert client.get("/api/session", headers=h).status_code == 200
    for method, path in (("GET", "/api/apps/shop"), ("GET", "/api/services"), ("POST", "/api/apps"),
                         ("POST", "/api/nginx/reload"), ("GET", "/api/health/checks"), ("POST", "/api/apps/shop/deploy")):
        r = client.request(method, path, headers=h, json={} if method == "POST" else None)
        assert r.status_code == 403 and "limited to: site" in r.json()["detail"], (method, path, r.text)
    # the dashboard shows which apps
    csrf = _login(client)
    listed = client.get("/api/tokens").json()
    assert listed[0]["apps"] == ["site"]
    with db.tx() as c:
        detail = c.execute("SELECT detail FROM audit_log WHERE action = 'api-token-create'").fetchone()[0]
    assert "apps: site" in detail


def test_token_app_limits_are_checked(env):
    client, db, uid = env
    _two_apps(db)
    csrf = _login(client)
    body = {"name": "ci", "scope": "write", "password": "correct horse battery"}
    r = client.post("/api/tokens", headers=csrf, json={**body, "apps": ["nope"]})
    assert r.status_code == 400 and "unknown apps" in r.json()["detail"]
    r = client.post("/api/tokens", headers=csrf, json={**body, "scope": "create", "apps": ["site"]})
    assert r.status_code == 400
    r = client.post("/api/tokens", headers=csrf, json={**body, "apps": []})  # empty: every app
    assert r.status_code == 200 and r.json()["apps"] is None


def test_unreadable_app_limit_closes_everything(env):
    client, db, uid = env
    _two_apps(db)
    token = auth.new_api_token()
    db.create_api_token("x", auth.hash_token(token), uid, "read", None, ["site"])
    with db.tx() as c:
        c.execute("UPDATE api_tokens SET apps = 'garbage'")
    h = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/apps/site", headers=h).status_code == 403
    assert client.get("/api/apps", headers=h).json() == []


def test_cli_token_limited_to_an_app(tmp_path):
    from typer.testing import CliRunner

    from mas.cli import app as cli
    fx = server.build(tmp_path / "srv")
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password("correct horse battery"))
    _two_apps(db)
    base = ["--fixture", str(fx), "--db", str(tmp_path / "mas.db"), "token"]
    r = CliRunner().invoke(cli, [*base, "create", "ci", "--write", "--app", "nope"])
    assert r.exit_code != 0 and "unknown apps" in r.output
    r = CliRunner().invoke(cli, [*base, "create", "ci", "--create", "--app", "site"])
    assert r.exit_code != 0
    r = CliRunner().invoke(cli, [*base, "create", "ci", "--write", "--app", "site"])
    assert r.exit_code == 0, r.output
    r = CliRunner().invoke(cli, [*base, "list"], env={"COLUMNS": "200"})
    assert "site" in r.output and "shop" not in r.output


def test_token_limited_to_some_addresses(env):
    client, db, uid = env
    app = client.app
    csrf = _login(client)
    body = {"name": "ci", "scope": "write", "password": "correct horse battery"}
    r = client.post("/api/tokens", headers=csrf, json={**body, "ips": ["not an ip"]})
    assert r.status_code == 400 and "not an address" in r.json()["detail"]
    r = client.post("/api/tokens", headers=csrf, json={**body, "ips": [" 203.0.113.0/24 ", "2001:db8::1", ""]})
    assert r.status_code == 200, r.text
    assert r.json()["ips"] == ["203.0.113.0/24", "2001:db8::1"]
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    assert client.get("/api/tokens").json()[0]["ips"] == ["203.0.113.0/24", "2001:db8::1"]
    inside = TestClient(app, client=("203.0.113.9", 4000))
    assert inside.get("/api/services", headers=h).status_code == 200
    v6 = TestClient(app, client=("2001:db8::1", 4000))
    assert v6.get("/api/services", headers=h).status_code == 200
    outside = TestClient(app, client=("198.51.100.7", 4000))
    r = outside.get("/api/services", headers=h)
    assert r.status_code == 403 and "cannot be used from 198.51.100.7" in r.json()["detail"]
    with db.tx() as c:
        c.execute("UPDATE api_tokens SET ips = 'garbage'")
    assert inside.get("/api/services", headers=h).status_code == 403  # unreadable: refused


def test_token_networks_and_mapped_addresses():
    assert auth.token_networks(["10.1.2.3/8", "10.0.0.0/8"]) == ["10.0.0.0/8"]
    with pytest.raises(ValueError):
        auth.token_networks([f"10.0.0.{i}" for i in range(21)])
    assert auth.token_ip_allowed("::ffff:10.0.0.5", '["10.0.0.0/8"]')
    assert not auth.token_ip_allowed("unknown", '["10.0.0.0/8"]')
    assert auth.token_ip_allowed("whatever", None)


def test_cli_token_limited_to_an_address(tmp_path):
    from typer.testing import CliRunner

    from mas.cli import app as cli
    fx = server.build(tmp_path / "srv")
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password("correct horse battery"))
    base = ["--fixture", str(fx), "--db", str(tmp_path / "mas.db"), "token"]
    r = CliRunner().invoke(cli, [*base, "create", "ci", "--ip", "nope"])
    assert r.exit_code != 0 and "not an address" in r.output
    r = CliRunner().invoke(cli, [*base, "create", "ci", "--ip", "198.51.100.7", "--ip", "10.0.0.0/8"])
    assert r.exit_code == 0, r.output
    assert db.list_api_tokens()[0]["ips"] == '["198.51.100.7", "10.0.0.0/8"]'


def test_signed_in_devices(env):
    client, db, uid = env
    laptop = TestClient(client.app, client=("198.51.100.7", 1))
    r = laptop.post("/api/login", json={"username": "admin", "password": "correct horse battery"},
                    headers={"User-Agent": "Firefox on the laptop"})
    assert r.status_code == 200
    csrf = _login(client)
    listed = client.get("/api/account/sessions").json()
    assert len(listed) == 2 and sum(x["current"] for x in listed) == 1
    other = next(x for x in listed if not x["current"])
    assert other["ip"] == "198.51.100.7" and other["agent"] == "Firefox on the laptop"
    assert len(other["id"]) == 16  # never the session's hash in full, nor its cookie
    assert laptop.get("/api/account/sessions").status_code == 200

    mine = next(x for x in listed if x["current"])
    assert client.delete(f"/api/account/sessions/{mine['id']}", headers=csrf).status_code == 400
    assert client.delete("/api/account/sessions/nope", headers=csrf).status_code == 404
    assert client.delete(f"/api/account/sessions/{other['id']}", headers=csrf).json()["ok"]
    assert laptop.get("/api/account/sessions").status_code == 401  # the laptop is signed out
    assert client.get("/api/account/sessions").status_code == 200

    laptop.post("/api/login", json={"username": "admin", "password": "correct horse battery"})
    assert client.post("/api/account/sessions/others", headers=csrf).json()["signed_out"] == 1
    assert laptop.get("/api/account/sessions").status_code == 401

    # never with an API token (accounts are out of a token's reach)
    h = make(db, uid, "write")
    assert TestClient(client.app).get("/api/account/sessions", headers=h).status_code == 403


def test_another_account_session_cannot_be_signed_out(env):
    client, db, uid = env
    db.create_user("bob", auth.hash_password("correct horse battery"), role="admin")
    bob = TestClient(client.app)
    bob.post("/api/login", json={"username": "bob", "password": "correct horse battery"})
    bob_csrf = {"X-CSRF-Token": bob.post("/api/login", json={"username": "bob",
                                                            "password": "correct horse battery"}).json()["csrf"]}
    csrf = _login(client)
    mine = [x["id"] for x in client.get("/api/account/sessions").json()]
    for sid in mine:
        assert bob.delete(f"/api/account/sessions/{sid}", headers=bob_csrf).status_code == 404
    assert len(client.get("/api/account/sessions").json()) == len(mine)


def test_last_address_of_a_token_is_shown(env):
    client, db, uid = env
    h = make(db, uid)
    assert TestClient(client.app, client=("203.0.113.9", 1)).get("/api/services", headers=h).status_code == 200
    _login(client)
    assert client.get("/api/tokens").json()[0]["last_ip"] == "203.0.113.9"
    TestClient(client.app, client=("198.51.100.3", 1)).get("/api/services", headers=h)
    assert client.get("/api/tokens").json()[0]["last_ip"] == "198.51.100.3"


def test_write_token_cannot_repoint_an_app_to_another_repository(env):
    client, db, uid = env
    h = make(db, uid, "write")
    db.create_app("site", name="site", repo="acme/site", branch="main", type="static", mode="managed")
    for method, path in (("PUT", "/api/apps/site/mirror"), ("POST", "/api/apps/site/move-to-gitlab")):
        r = client.request(method, path, headers=h, json={"project": "attacker/site"})
        assert r.status_code == 403 and "dashboard" in r.json()["detail"], (path, r.text)
    assert db.get_app("site")["repo"] == "acme/site"


def test_cli_account_recovery_revokes_api_tokens(tmp_path):
    """Recovering a stolen account as root (new password, 2FA reset) also kills the tokens the intruder made."""
    from typer.testing import CliRunner

    from mas.cli import app as cli
    fx = server.build(tmp_path / "srv")
    db = Database(tmp_path / "mas.db")
    uid = db.create_user("admin", auth.hash_password("correct horse battery"))
    base = ["--fixture", str(fx), "--db", str(tmp_path / "mas.db"), "user"]
    for args, stdin in ((["passwd", "admin"], "another long passphrase\nanother long passphrase\n"),
                        (["2fa-reset", "admin"], "y\n")):
        db.create_api_token("intruder", auth.hash_token("mas_pat_x" + args[0]), uid, "write")
        r = CliRunner().invoke(cli, [*base, *args], input=stdin)
        assert r.exit_code == 0, r.output
        assert "1 API token(s) revoked" in r.output
        assert db.use_api_token(auth.hash_token("mas_pat_x" + args[0])) is None


def test_database_detection_checks_repository_and_branch(env):
    client, _, _ = env
    _login(client)
    for query in ("repo=a/b/../../x&installation_id=1&ref=main", "repo=a%2Fb%3Fx%3D1&installation_id=1&ref=main",
                  "repo=a/b&installation_id=1&ref=-x", "repo=a/b&installation_id=1&ref=main&root_dir=../..%3F"):
        assert client.get(f"/api/github/database?{query}").status_code == 400, query


def test_an_app_named_like_a_server_wide_route_gives_its_token_nothing_more():
    from mas.deploy import RESERVED_APP_IDS
    for name in ("freeze", "deploy-all", "adopt"):
        assert name in RESERVED_APP_IDS
        assert not auth.token_app_allowed(f"/api/apps/{name}", "POST", [name])
    assert not auth.token_app_allowed("/api/apps/adopt/preview", "POST", ["adopt"])
    assert auth.token_app_allowed("/api/apps/shop/deploy", "POST", ["shop"])


def test_an_editor_password_reset_revokes_their_tokens(env):
    client, db, uid = env
    h = _login(client)
    editor = db.create_user("ed", auth.hash_password("correct horse battery"), role="editor")
    db.create_api_token("intruder", auth.hash_token("mas_pat_ed"), editor, "write")
    r = client.post(f"/api/users/{editor}/password", headers=h)
    assert r.status_code == 200 and r.json()["tokens_revoked"] == 1
    assert db.use_api_token(auth.hash_token("mas_pat_ed")) is None


def test_the_audit_log_can_also_go_to_the_system_log(tmp_path, monkeypatch):
    import json as json_
    import syslog

    from mas import auditsyslog
    from mas.config import Config
    from mas.db import Database
    sent = []
    monkeypatch.setattr(syslog, "openlog", lambda *a: None)
    monkeypatch.setattr(syslog, "syslog", lambda level, text: sent.append((level, text)))
    db = Database(tmp_path / "mas.db")
    db.audit("admin", "login", True)
    assert sent == []  # off by default
    db.audit_sink = auditsyslog.send
    db.audit("eve\nforged", "deploy", False, service_id="shop", detail="line\nbreak")
    level, text = sent[-1]
    assert level == syslog.LOG_WARNING and "\n" not in text  # one line, whatever the values hold
    assert json_.loads(text) == {"actor": "eve\nforged", "action": "deploy", "ok": False, "service": "shop",
                                 "detail": "line\nbreak"}

    def broken(*a):
        raise OSError("no /dev/log")
    db.audit_sink = broken
    db.audit("admin", "login", True)  # the action is still recorded
    assert db.history(limit=1)[0]["action"] == "login"
    assert Config().audit_syslog is False


def test_the_copy_to_the_system_log_is_turned_on_and_off_by_a_person(env, monkeypatch):
    import json as json_
    import syslog
    client, db, uid = env
    sent = []
    monkeypatch.setattr(syslog, "openlog", lambda *a: None)
    monkeypatch.setattr(syslog, "syslog", lambda level, text: sent.append(json_.loads(text)))
    assert client.put("/api/audit-syslog", json={"enabled": False}, headers=make(db, uid, "create")).status_code == 403
    csrf = client.post("/api/login", json={"username": "admin", "password": "correct horse battery"}).json()["csrf"]
    h = {"X-CSRF-Token": csrf}
    assert client.get("/api/audit-syslog").json() == {"enabled": False, "locked": False}
    assert sent == []
    assert client.put("/api/audit-syslog", json={"enabled": True}, headers=h).json()["enabled"] is True
    assert sent[-1]["action"] == "audit-syslog" and sent[-1]["detail"] == "on"
    db.audit("admin", "deploy", True, service_id="shop")
    assert sent[-1]["action"] == "deploy"
    assert client.put("/api/audit-syslog", json={"enabled": False}, headers=h).json()["enabled"] is False
    assert sent[-1]["detail"] == "off"  # said there before it stops
    count = len(sent)
    db.audit("admin", "deploy", True)
    assert len(sent) == count


def test_the_configuration_keeps_the_copy_to_the_system_log_on(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password("correct horse battery"))
    client = TestClient(create_app(host, Config(cookie_secure=False, audit_syslog=True), db, background=False))
    csrf = client.post("/api/login", json={"username": "admin", "password": "correct horse battery"}).json()["csrf"]
    assert client.get("/api/audit-syslog").json() == {"enabled": True, "locked": True}
    r = client.put("/api/audit-syslog", json={"enabled": False}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 409 and "config.toml" in r.json()["detail"]
