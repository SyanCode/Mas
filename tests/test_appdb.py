"""Apps and the Supabase of this server: detection, connection, migrations at deploy, dev imports."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.appdb import connection_variables, detect, role_of, role_sql
from mas.config import Config
from mas.db import Database
from mas.deploy import DeployError, ReleaseLog
from mas.envcrypt import decrypt_env, encrypt_env, load_fernet
from mas.host import FixtureHost
from mas.supabase import SupabaseError, jwt_hs256

PASSWORD = "correct horse battery"
PACKAGE = json.dumps({"dependencies": {"@supabase/supabase-js": "^2.45.0", "react": "^19"},
                      "devDependencies": {"vite": "^6"}})
ENV_EXAMPLE = ("# Supabase\nVITE_SUPABASE_URL=\nVITE_SUPABASE_ANON_KEY=\nVITE_SUPABASE_SERVICE_ROLE_KEY=\n"
               "export SUPABASE_SECRET_KEY=x\nDIRECT_URL=\nOTHER=1\n")


def test_detection_reads_the_repository():
    paths = ["web/package.json", "web/.env.example", "web/supabase/config.toml", "web/supabase/seed.sql",
             "web/supabase/migrations/20240102000000_posts.sql", "web/supabase/migrations/20240101000000_init.sql",
             "web/supabase/migrations/notes.md", "supabase/migrations/1_other_app.sql"]
    found = detect({"web/package.json": PACKAGE, "web/.env.example": ENV_EXAMPLE}, paths, root="web")
    assert found["uses_supabase"] and found["folder"] == "web/supabase" and found["seed"]
    assert [m["file"] for m in found["migrations"]] == ["20240101000000_init.sql", "20240102000000_posts.sql"]
    assert found["migrations"][0] == {"version": "20240101000000", "name": "init", "file": "20240101000000_init.sql"}
    assert found["variables"] == {"VITE_SUPABASE_URL": "url", "VITE_SUPABASE_ANON_KEY": "anon_key",
                                  "VITE_SUPABASE_SERVICE_ROLE_KEY": "service_role_key",
                                  "SUPABASE_SECRET_KEY": "service_role_key", "DIRECT_URL": "database_url"}
    assert found["prefixes"] == ["VITE_"]
    assert not detect({"package.json": '{"dependencies": {"react": "19"}}'}, ["package.json"])["uses_supabase"]
    assert detect({"requirements.txt": "fastapi\nsupabase==2.9\n"}, ["requirements.txt"])["uses_supabase"]
    for name, role in (("PUBLIC_SUPABASE_URL", "url"), ("NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY", "anon_key"),
                       ("SUPABASE_KEY", "anon_key"), ("SUPABASE_SERVICE_ROLE_KEY", "service_role_key"),
                       ("POSTGRES_PRISMA_URL", "database_url"), ("STRIPE_KEY", None)):
        assert role_of(name) == role, name


def test_secrets_never_go_to_the_browser():
    found = detect({"package.json": PACKAGE, ".env.example": ENV_EXAMPLE}, ["package.json", ".env.example"])
    creds = {"url": "https://db.example.com", "anon_key": "anon", "service_role_key": "service",
             "database_url": "postgresql://postgres:pw@127.0.0.1:7102/postgres"}
    env, refused = connection_variables(found, creds)
    assert env["VITE_SUPABASE_URL"] == "https://db.example.com" and env["VITE_SUPABASE_ANON_KEY"] == "anon"
    assert env["NEXT_PUBLIC_SUPABASE_URL"] == "https://db.example.com"  # the usual names are always there
    assert env["SUPABASE_SECRET_KEY"] == "service" and env["DIRECT_URL"].startswith("postgresql://")
    assert refused == ["VITE_SUPABASE_SERVICE_ROLE_KEY"] and "VITE_SUPABASE_SERVICE_ROLE_KEY" not in env


class Repo:
    """GitHub for one repository: {path: text}."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def head(self, installation_id, repo, branch):
        return "c0"

    def tree(self, installation_id, repo, ref):
        return [{"path": p, "size": len(d)} for p, d in self.files.items()]

    def read_file(self, installation_id, repo, path, ref):
        return (self.files[path].encode(), "sha") if path in self.files else (None, None)


@pytest.fixture
def env(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    config = Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key")
    app = create_app(host, config, db, background=False)
    queued: list[str] = []
    app.state.deployer.enqueue = lambda app_id, trigger, actor, sha=None, rollback_to=None: queued.append(app_id) or 9
    repo = Repo({"package.json": PACKAGE, ".env.example": ENV_EXAMPLE, "supabase/seed.sql": "insert;",
                 "supabase/migrations/20240101000000_init.sql": "create table a();",
                 "supabase/migrations/20240102000000_posts.sql": "create table posts();"})
    appdb = app.state.appdb
    appdb.github = lambda: repo
    host._commands["docker exec supabase-db psql -h 127.0.0.1 -U supabase_admin *"] = {"returncode": 0}
    host._commands["docker cp *"] = {"returncode": 0}
    host._commands["docker exec supabase-db cp *"] = {"returncode": 0}
    db.create_app("web", name="web", repo="acme/web", branch="main", installation_id=7, type="static",
                  mode="managed")
    client = TestClient(app)
    csrf = client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]
    return client, db, host, config, appdb, queued, {"X-CSRF-Token": csrf}


def run_supabase(db, host, config):
    fernet = load_fernet(host, config.secret_key_path)
    db.save_supabase("supabase", status="running", dir="/srv/mas/supabase/supabase", domain="db.example.com",
                     ports=json.dumps({"kong_http": 7100, "postgres": 7102}),
                     secrets=encrypt_env(fernet, {"ANON_KEY": "anon", "SERVICE_ROLE_KEY": "service", "JWT_SECRET": "j" * 64,
                                                  "POSTGRES_PASSWORD": "pw", "DASHBOARD_USERNAME": "u",
                                                  "DASHBOARD_PASSWORD": "p"}))


def test_connect_reads_the_repository(env):
    client, db, host, config, appdb, queued, h = env
    info = client.get("/api/apps/web/database").json()
    assert info["instance"] is None and info["connected"] is None and info["found"]["uses_supabase"]
    assert [m["applied"] for m in info["migrations"]] == [None, None]
    assert client.post("/api/apps/web/supabase", headers=h).status_code == 409  # nothing running yet

    run_supabase(db, host, config)
    r = client.post("/api/apps/web/supabase", json={"seed": True}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == ["VITE_SUPABASE_SERVICE_ROLE_KEY"] and r.json()["migrations"] == 2
    assert queued == ["web"]
    app_env = decrypt_env(load_fernet(host, config.secret_key_path), db.get_app("web")["env"])
    assert app_env["VITE_SUPABASE_URL"] == "https://db.example.com" and app_env["VITE_SUPABASE_ANON_KEY"] == "anon"
    # the service key of a site with its own role names a key role of that site: its tables only, never
    # service_role, and revocable
    claims = json.loads(base64.urlsafe_b64decode(app_env["SUPABASE_SECRET_KEY"].split(".")[1] + "=="))
    key = db.get_setting("supabase_key_role:web")
    assert claims["role"] == key and key.startswith("mas_web_k") and claims["iss"] == "supabase"
    assert "VITE_SUPABASE_SERVICE_ROLE_KEY" not in app_env
    assert app_env["SUPABASE_SECRET_KEY"] == jwt_hs256(
        {"iss": "supabase", "iat": claims["iat"], "exp": claims["exp"], "role": key}, "j" * 64)
    host._commands["docker exec supabase-db psql * -qAt -c *schema_migrations*"] = {"output": "20240101000000\n"}
    info = client.get("/api/apps/web/database").json()
    assert info["connected"] == "local" and info["seed_pending"]
    assert [m["applied"] for m in info["migrations"]] == [True, False]
    assert "VITE_SUPABASE_URL" in info["variables"]


def release(host, files: dict[str, str]) -> str:
    rel = "/srv/mas/apps/web/releases/abc"
    for path, text in files.items():
        host.makedirs(f"{rel}/{path.rsplit('/', 1)[0]}")
        host.write_text(f"{rel}/{path}", text)
    return rel


def test_migrations_run_before_the_build(env, tmp_path):
    client, db, host, config, appdb, queued, h = env
    run_supabase(db, host, config)
    appdb.connect("web", "admin", seed=True)
    rel = release(host, {"supabase/migrations/20240101000000_init.sql": "create table a();",
                         "supabase/migrations/20240102000000_posts.sql": "create table posts();",
                         "supabase/migrations/readme.md": "x", "supabase/seed.sql": "insert into a values ();"})
    host._commands["docker exec supabase-db psql * -qAt -c *schema_migrations*"] = {"output": "20240101000000\n"}
    host._commands["docker exec supabase-db psql * -c notify*"] = {"returncode": 0}
    host._commands["docker cp *"] = {"returncode": 0}
    host._commands["docker exec supabase-db psql * -f /tmp/mas-*"] = {"returncode": 0}
    scripts: list[str] = []
    roles: list[str | None] = []
    real_run = appdb.supabase.run_sql_file
    appdb.supabase.run_sql_file = lambda sql, single_transaction=True, role=None: (
        scripts.append(sql) or roles.append(role) or real_run(sql, role=role))
    host._commands["docker exec supabase-db psql -h 127.0.0.1 -U mas_web * -f /tmp/mas-*"] = {"returncode": 0}
    lines: list[str] = []
    appdb.migrate_release(db.get_app("web"), rel, ReleaseLog(tmp_path / "r.log", lines.append))
    assert roles[0] == "supabase_admin" and "create role mas_web" in scripts[0]  # the role, repaired first
    del scripts[0], roles[0]
    assert len(scripts) == 2  # the second migration, then the seed
    assert "create table posts();" in scripts[0]
    assert "values ('20240102000000', 'posts')" in scripts[0] and "init" not in scripts[0]
    assert "\ninsert into a values ();\n" in scripts[1]
    # psql reads the repository's SQL as one dollar-quoted string: none of its backslash commands can run
    for script in scripts:
        assert script.startswith("DO $mas_") and " BEGIN EXECUTE $mas_" in script
    assert scripts[0].rstrip().endswith("values ('20240102000000', 'posts');")  # recorded outside, by Mas
    assert roles == ["mas_web", "mas_web"]  # a new connection: the site's own role, not postgres
    assert any("running as mas_web" in line for line in lines)
    assert any("1 migration(s) applied, 1 already there" in line for line in lines)
    assert db.get_setting("supabase_seed:web") is None  # loaded once
    assert any(a[:2] == ["docker", "cp"] and a[3].startswith("supabase-db:/tmp/mas-") for a in host.executed)

    host._commands = {"docker exec supabase-db psql -h 127.0.0.1 -U mas_web * -f /tmp/mas-*": {
        "returncode": 3, "stderr": "ERROR: must be owner of table objects"},
        **{k: v for k, v in host._commands.items() if "mas_web" not in k}}
    with pytest.raises(DeployError, match="storage policies"):
        appdb.migrate_release(db.get_app("web"), rel, ReleaseLog(tmp_path / "r1.log"))
    db.set_setting("supabase_db_mode:web", "owner")  # full rights: postgres, as before
    host._commands["docker exec supabase-db psql * -f /tmp/mas-*"] = {"returncode": 3, "stderr": "ERROR: boom"}
    with pytest.raises(DeployError, match="boom"):
        appdb.migrate_release(db.get_app("web"), rel, ReleaseLog(tmp_path / "r2.log"))
    # an app connected elsewhere (supabase.com) is left alone
    db.update_app("web", env=encrypt_env(load_fernet(host, config.secret_key_path),
                                         {"SUPABASE_URL": "https://x.supabase.co"}))
    appdb.migrate_release(db.get_app("web"), rel, ReleaseLog(tmp_path / "r3.log"))


def test_connected_after_install(env, tmp_path):
    client, db, host, config, appdb, queued, h = env
    started = []
    appdb.supabase.start_install = lambda domain, components=None: started.append((domain, components))
    r = client.post("/api/supabase", json={"domain": None, "components": [], "connect": ["web"], "seed": True},
                    headers=h)
    assert r.status_code == 200, r.text
    assert started == [(None, [])] and client.get("/api/apps/web/database").json()["queued"]
    assert client.post("/api/supabase", json={"connect": ["nope"]}, headers=h).status_code == 400
    run_supabase(db, host, config)
    lines: list[str] = []
    for hook in appdb.supabase.on_installed:
        hook(ReleaseLog(tmp_path / "i.log", lines.append))
    assert queued == ["web"] and any(line.startswith("connected web:") for line in lines)
    assert not client.get("/api/apps/web/database").json()["queued"]
    assert db.get_setting("supabase_seed:web") == "1"


def test_new_app_connected_before_its_first_build(env):
    client, db, host, config, appdb, queued, h = env
    run_supabase(db, host, config)
    found = client.get("/api/github/database", params={"repo": "acme/web", "installation_id": 7, "ref": "main"})
    assert found.json()["uses_supabase"] and len(found.json()["migrations"]) == 2
    body = {"id": "shop", "repo": "acme/web", "branch": "main", "installation_id": 7, "type": "static",
            "supabase": True}
    r = client.post("/api/apps", json=body, headers=h)
    assert r.status_code == 200, r.text
    app_env = decrypt_env(load_fernet(host, config.secret_key_path), db.get_app("shop")["env"])
    assert app_env["VITE_SUPABASE_URL"] == "https://db.example.com"
    assert queued == ["shop"]  # one deploy, already connected


def test_import_a_dev_database(env):
    client, db, host, config, appdb, queued, h = env
    run_supabase(db, host, config)
    url = "postgresql://postgres.abc:s3cret@aws-0-eu.pooler.supabase.com:5432/postgres"
    seen: list[tuple[list[str], dict]] = []
    host.stream_hooks.append(lambda argv, cwd, env: seen.append((argv, env or {})))
    host._commands["docker exec -e SRC -e PGPASSWORD supabase-db sh -c *pg_tables*"] = {"output": "posts\nprofiles\n"}
    host._commands["docker exec -e SRC -e PGPASSWORD supabase-db sh -c *server_version_num*"] = {"output": "170004\n"}
    host._commands["docker exec -e SRC -e PGPASSWORD supabase-db sh -c *pg_views*"] = {"output": "type mood\nview recent\n"}
    host._commands["docker exec supabase-db psql * -qAt -c select tablename*"] = {"output": "posts\n"}
    host._commands["docker exec supabase-db psql * -c drop *"] = {"returncode": 0}
    for pattern in ("docker exec supabase-db pg_dump *", "docker exec supabase-db pg_restore --list *", "docker cp *",
                    "docker exec supabase-db rm *"):
        host._commands[pattern] = {"returncode": 0}  # the backup taken before anything is dropped
    real_run = host.run

    def run(argv, timeout=None):
        if argv[:2] == ["docker", "cp"] and argv[2].startswith("supabase-db:"):
            Path(argv[3]).write_bytes(b"PGDMP")  # what docker cp copies out
        return real_run(argv, timeout)
    host.run = run
    host._commands["docker exec supabase-db psql * -c notify*"] = {"returncode": 0}
    host._commands["bash -o pipefail -c *"] = {"returncode": 0}
    host._commands["docker exec supabase-db psql * -qAt -c select c.relname*"] = {"output": "profiles\n"}

    bad = client.post("/api/apps/web/database/import", json={"url": "mysql://x@y/z"}, headers=h)
    assert bad.status_code == 400
    r = client.post("/api/apps/web/database/import", json={"url": url}, headers=h)
    assert r.status_code == 400 and "posts" in r.json()["detail"]  # would overwrite a table
    r = client.post("/api/apps/web/database/import", json={"url": url, "replace": True, "with_data": False},
                    headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["tables"] == ["posts", "profiles"] and r.json()["replaced"] == ["posts"]
    assert r.json()["connected"]["variables"]  # linked to the app right away
    assert queued == ["web"]
    script = next(argv for argv, _ in seen if argv[0] == "bash")[-1]
    assert "psql -h 127.0.0.1 -U mas_web" in script  # the site owns what is imported, connected or not before
    assert "postgres:17-alpine" in script and "--schema-only" in script and "--schema=public" in script
    assert all(url not in " ".join(argv) for argv, _ in seen)  # only in the environment
    # psql and pg_dump get "$SRC" on their command line (seen by ps): it holds no password, PGPASSWORD does
    assert all(env.get("SRC") == "postgresql://postgres.abc@aws-0-eu.pooler.supabase.com:5432/postgres"
               and env.get("PGPASSWORD") == "s3cret" for _, env in seen)
    assert all("s3cret" not in " ".join(argv) for argv, _ in seen) and "-e PGPASSWORD" in script
    dumped = [i for i, a in enumerate(host.executed) if "pg_dump" in a]
    drop = next(i for i, a in enumerate(host.executed) if " ".join(a).count("drop "))
    assert dumped and dumped[0] < drop  # a fresh backup first
    # the drops go with the load, in its single transaction: a failed import leaves the tables in place
    assert host.executed[drop][0] == "bash" and ("echo 'drop view if exists public.\"recent\"; drop table if exists "
                                                 'public."posts"; drop type if exists public."mood";\'; echo \'DO $') in script
    assert all("cascade" not in " ".join(a) for a in host.executed)  # another site's view stops the import
    assert "CREATE OR REPLACE" in script  # functions of the dev database replace the ones already here
    # the dump is written by the source server: psql gets it as one dollar-quoted EXECUTE, never as commands
    tag = script.split("EXECUTE $", 1)[1].split("$", 1)[0]
    assert tag.startswith("mas_") and f"echo '${tag}$; END ${tag}_do$;'" in script and "|| exit 3" in script
    assert r.json()["no_rls"] == ["profiles"]  # readable with the public anon key: shown to the user
    assert json.loads(db.get_setting("supabase:tables")) == {"posts": "web", "profiles": "web"}
    history = db.history(None, 20)
    assert any(e["action"] == "supabase-import" and e["ok"] and "pooler.supabase.com" in e["detail"]
               and "s3cret" not in e["detail"] for e in history)


def test_shared_supabase_keys_only_where_the_code_reads_them():
    found = detect({"package.json": PACKAGE}, ["package.json"])
    creds = {"url": "https://db.example.com", "anon_key": "anon", "service_role_key": "service",
             "database_url": "postgresql://postgres:pw@127.0.0.1:7102/postgres"}
    env, _ = connection_variables(found, creds)
    assert env["SUPABASE_URL"] == "https://db.example.com" and env["SUPABASE_ANON_KEY"] == "anon"
    assert "service" not in env.values() and not any(v.startswith("postgresql://") for v in env.values())


def test_tokens_cannot_queue_a_connect(env):
    client, db, host, config, appdb, queued, h = env
    started = []
    appdb.supabase.start_install = lambda domain, components=None: started.append(domain)
    token = auth.new_api_token()
    db.create_api_token("ci", auth.hash_token(token), db.get_user("admin")["id"], "write", None)
    th = {"Authorization": f"Bearer {token}"}
    r = client.post("/api/supabase", json={"connect": ["web"]}, headers=th)
    assert r.status_code == 403 and not started and not db.get_setting("supabase_connect_queue")
    # a failed install queues nothing either
    appdb.supabase.start_install = lambda domain, components=None: (_ for _ in ()).throw(
        SupabaseError("already installed"))
    r = client.post("/api/supabase", json={"connect": ["web"]}, headers=h)
    assert r.status_code == 409 and not db.get_setting("supabase_connect_queue")


def test_import_never_drops_another_sites_objects(env):
    client, db, host, config, appdb, queued, h = env
    run_supabase(db, host, config)
    url = "postgresql://postgres:x@dev.example.com:5432/postgres"
    host._commands["docker exec -e SRC -e PGPASSWORD supabase-db sh -c *pg_tables*"] = {"output": "posts\n"}
    host._commands["docker exec -e SRC -e PGPASSWORD supabase-db sh -c *pg_views*"] = {"output": "function is_admin\n"}
    host._commands["docker exec supabase-db psql * -qAt -c select tablename*"] = {"output": "posts\n"}
    host._commands["docker exec supabase-db psql * -qAt -c select 'view '*"] = {"output": "function is_admin\n"}
    db.set_setting("supabase:tables", json.dumps({"posts": "shop"}))
    r = client.post("/api/apps/web/database/import", json={"url": url, "replace": True}, headers=h)
    assert r.status_code == 400 and "posts (shop)" in r.json()["detail"]
    assert not any("drop" in " ".join(a) for a in host.executed)

    # another site uses this Supabase: an unrecorded table, or a function it may call, is not replaced either
    db.set_setting("supabase:tables", None)
    db.create_app("shop", name="shop", repo="acme/shop", branch="main", installation_id=7, type="static",
                  mode="managed")
    fernet = load_fernet(host, config.secret_key_path)
    db.update_app("shop", env=encrypt_env(fernet, {"SUPABASE_URL": "https://db.example.com"}))
    r = client.post("/api/apps/web/database/import", json={"url": url, "replace": True}, headers=h)
    assert r.status_code == 400 and "posts (unknown owner)" in r.json()["detail"]
    host._commands["docker exec supabase-db psql * -qAt -c select tablename*"] = {"output": ""}
    r = client.post("/api/apps/web/database/import", json={"url": url, "replace": True}, headers=h)
    assert r.status_code == 400 and "function is_admin" in r.json()["detail"]
    assert not any("drop" in " ".join(a) for a in host.executed)


def test_each_site_has_its_own_database_role(env):
    client, db, host, config, appdb, queued, h = env
    run_supabase(db, host, config)
    appdb.github = lambda: Repo({"package.json": PACKAGE, ".env.example": "DATABASE_URL=\n"})
    files: list[tuple[str, str | None]] = []
    real_file = appdb.supabase.run_sql_file
    appdb.supabase.run_sql_file = lambda sql, single_transaction=True, role=None: (
        files.append((sql, role)) or real_file(sql, role=role))
    r = client.post("/api/apps/web/supabase", headers=h)
    assert r.status_code == 200, r.text
    fernet = load_fernet(host, config.secret_key_path)
    url = decrypt_env(fernet, db.get_app("web")["env"])["DATABASE_URL"]
    password = fernet.decrypt(db.get_setting("supabase_role:web").encode()).decode()
    assert url == f"postgresql://mas_web:{password}@127.0.0.1:7102/postgres" and "pw@" not in url
    setup = next(sql for sql, role in files if role == "supabase_admin")
    assert not any(password in " ".join(a) for a in host.executed)  # never on a command line
    assert "create role mas_web login noinherit nosuperuser nobypassrls" in setup
    assert "grant references, trigger on auth.users to mas_web" in setup and password not in str(db.history(None, 20))
    info = client.get("/api/apps/web/database").json()
    assert info["db_mode"] == "own" and info["db_role"] == "mas_web"

    # full rights: the recorded tables go back to postgres and DATABASE_URL to the owner
    db.set_setting("supabase:tables", json.dumps({"posts": "web", "orders": "shop"}))
    host._commands["docker exec supabase-db psql * -qAt -c select tablename*"] = {"output": "posts\norders\n"}
    r = client.put("/api/apps/web/database/mode", json={"mode": "owner"}, headers=h)
    assert r.status_code == 200 and r.json()["tables"] == 1, r.text
    assert any('alter table public."posts" owner to postgres;' == a[-1] for a in host.executed)
    assert not any("orders" in a[-1] and "owner to" in a[-1] for a in host.executed)
    assert decrypt_env(fernet, db.get_app("web")["env"])["DATABASE_URL"].startswith("postgresql://postgres:pw@")
    assert client.put("/api/apps/web/database/mode", json={"mode": "root"}, headers=h).status_code == 422

    # a site connected before this change keeps the owner
    db.create_app("old", name="old", repo="acme/web", branch="main", installation_id=7, type="static",
                  mode="managed")
    db.update_app("old", env=encrypt_env(fernet, {"SUPABASE_URL": "https://db.example.com"}))
    appdb.connect("old", "admin", deploy=False)
    assert appdb.mode("old") == "owner"

    # deleting the site removes its role, keeping its tables
    host._commands["docker exec supabase-db psql -h 127.0.0.1 -U supabase_admin *"] = {"returncode": 0}
    client.put("/api/apps/web/database/mode", json={"mode": "own"}, headers=h)
    assert appdb.forget("web") == "removed the database role mas_web (its tables are kept)"
    assert "reassign owned by mas_web to postgres" in host.executed[-1][-1]
    assert db.get_setting("supabase_role:web") is None


def test_a_deleted_site_tables_are_not_handed_to_a_new_app_of_the_same_id(env):
    client, db, host, config, appdb, queued, h = env
    db.set_setting("supabase:tables", json.dumps({"posts": "web", "notes": "other"}))
    appdb.forget("web")
    assert json.loads(db.get_setting("supabase:tables")) == {"notes": "other"}


def test_the_supabase_vhost_name_is_never_an_app_id(env):
    from mas.deploy import DeployError, validate_app
    with pytest.raises(DeployError, match="reserved"):
        validate_app("supabase", "acme/web", "main", None, "static")


def test_the_full_service_key_is_a_choice(env):
    client, db, host, config, appdb, queued, h = env
    run_supabase(db, host, config)
    client.post("/api/apps/web/supabase", headers=h)
    fernet = load_fernet(host, config.secret_key_path)
    assert client.get("/api/apps/web/database").json()["service_scope"] == "site"
    r = client.put("/api/apps/web/database/service-key", json={"scope": "all"}, headers=h)
    assert r.status_code == 200, r.text
    assert decrypt_env(fernet, db.get_app("web")["env"])["SUPABASE_SECRET_KEY"] == "service"
    assert client.get("/api/apps/web/database").json()["service_scope"] == "all"
    client.put("/api/apps/web/database/service-key", json={"scope": "site"}, headers=h)
    assert decrypt_env(fernet, db.get_app("web")["env"])["SUPABASE_SECRET_KEY"] != "service"
    # full rights over the database: a key limited to the site would reach nothing
    client.put("/api/apps/web/database/mode", json={"mode": "owner"}, headers=h)
    assert decrypt_env(fernet, db.get_app("web")["env"])["SUPABASE_SECRET_KEY"] == "service"
    assert client.put("/api/apps/web/database/service-key", json={"scope": "site"}, headers=h).status_code == 400
    # a role created now is never one PostgREST switches to; one of an older Mas keeps its key working
    assert "grant mas_web to authenticator" not in role_sql("mas_web", "a" * 48)
    assert "revoke mas_web from authenticator" in role_sql("mas_web", "a" * 48)
    assert "grant mas_web to authenticator" in role_sql("mas_web", "a" * 48, legacy_key=True).split("else")[1]


def test_a_site_service_key_can_be_revoked(env):
    from mas.appdb import key_role_sql
    client, db, host, config, appdb, queued, h = env
    run_supabase(db, host, config)
    files: list[str] = []
    real_file = appdb.supabase.run_sql_file
    appdb.supabase.run_sql_file = lambda sql, single_transaction=True, role=None: (
        files.append(sql) or real_file(sql, role=role))
    client.post("/api/apps/web/supabase", headers=h)
    fernet = load_fernet(host, config.secret_key_path)
    first = decrypt_env(fernet, db.get_app("web")["env"])["SUPABASE_SECRET_KEY"]
    old = db.get_setting("supabase_key_role:web")
    assert any(f"grant {old} to authenticator" in sql and "revoke mas_web from authenticator" in sql for sql in files)
    queued.clear()
    r = client.post("/api/apps/web/database/service-key/rotate", headers=h)
    assert r.status_code == 200, r.text
    new = db.get_setting("supabase_key_role:web")
    assert new != old and new.startswith("mas_web_k")
    assert any(f"drop role {old};" in sql and f"grant {new} to authenticator" in sql for sql in files)
    assert decrypt_env(fernet, db.get_app("web")["env"])["SUPABASE_SECRET_KEY"] != first and queued == ["web"]
    # the key of the whole Supabase is not rotated this way
    client.put("/api/apps/web/database/service-key", json={"scope": "all"}, headers=h)
    assert client.post("/api/apps/web/database/service-key/rotate", headers=h).status_code == 400
    # a deleted site's key role goes with it: a later app of the same id never brings the old key back
    host._commands["docker exec supabase-db psql -h 127.0.0.1 -U supabase_admin *"] = {"returncode": 0}
    client.put("/api/apps/web/database/service-key", json={"scope": "site"}, headers=h)
    appdb.forget("web")
    assert any(f"drop role {new};" in " ".join(a) for a in host.executed)
    assert db.get_setting("supabase_key_role:web") is None
    with pytest.raises(AssertionError):
        key_role_sql("mas_web", "mas_web_k1234567z", None)


def test_repository_sql_cannot_run_psql_commands_nor_be_a_link(env, tmp_path):
    import os
    from mas.supabase import SupabaseError, SupabaseManager
    sealed = SupabaseManager.sealed("select 1;\n\\c \"host=127.0.0.1 user=supabase_admin\"\n\\! id\n")
    tag = sealed.split("$")[1].removesuffix("_do")
    assert sealed.count(f"${tag}$") == 2 and sealed.index("\\c") > sealed.index(f"EXECUTE ${tag}$")
    import mas.supabase as sb
    real_hex = sb.secrets.token_hex
    sb.secrets.token_hex = lambda n: "0" * (2 * n)
    try:
        with pytest.raises(SupabaseError):  # a file written to close the delimiter
            SupabaseManager.sealed(f"$mas_{'0' * 24}$; \\! id")
    finally:
        sb.secrets.token_hex = real_hex
    client, db, host, config, appdb, queued, h = env
    run_supabase(db, host, config)
    appdb.connect("web", "admin")
    rel = release(host, {"supabase/migrations/.keep": ""})
    secret = host.real("/root/private.txt")
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("TOPSECRET")
    os.symlink(secret, host.real(f"{rel}/supabase/migrations/20240101000000_leak.sql"))
    host._commands["docker exec supabase-db psql * -qAt -c *schema_migrations*"] = {"output": ""}
    host._commands["docker exec supabase-db psql * -c *"] = {"returncode": 0}
    host._commands["docker cp *"] = {"returncode": 0}
    host._commands["docker exec supabase-db psql * -f /tmp/mas-*"] = {"returncode": 0}
    sent: list[str] = []
    appdb.supabase.run_sql_file = lambda sql, single_transaction=True, role=None: sent.append(sql) or ""
    with pytest.raises(DeployError, match="link"):
        appdb.migrate_release(db.get_app("web"), rel, ReleaseLog(tmp_path / "r.log"))
    assert not any("TOPSECRET" in s for s in sent)
    # a pull request's preview never runs its migrations on the shared database
    os.unlink(host.real(f"{rel}/supabase/migrations/20240101000000_leak.sql"))
    host.write_text(f"{rel}/supabase/migrations/20240101000000_x.sql", "drop table customers;")
    db.update_app("web", environment="preview")
    lines: list[str] = []
    appdb.migrate_release(db.get_app("web"), rel, ReleaseLog(tmp_path / "p.log", lines.append))
    assert not any("drop table" in s for s in sent) and any("not run for previews" in x for x in lines)
