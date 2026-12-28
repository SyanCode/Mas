"""Phase 2.5 (health checks) and phase 3 (GitHub, deployment pipeline)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

import pytest
import server
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from mas import auth, templates
from mas.api import create_app
from mas.config import Config, load_config, save_section
from mas.db import Database
from mas.deploy import (DeployError, Deployer, ReleaseLog, app_paths, replacement_plan, used_ports, validate_app,
                        validate_backends)
from mas.envcrypt import EnvError, decrypt_env, encrypt_env, load_fernet, parse_env, systemd_env_file
from mas.github import app_jwt, git_auth_env, repo_from_remote, verify_signature
from mas.health import check_certificates, check_dns, check_nginx, load_lineages
from mas.host import FixtureHost
from mas.state import Scanner

SHA1 = "1" * 40
SHA2 = "2" * 40
SHA3 = "3" * 40


# -- GitHub helpers ----------------------------------------------------------------


def test_app_jwt_is_a_valid_rs256_token():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    token = app_jwt(1234, pem, now=1_700_000_000)
    header, payload, signature = token.split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
    assert json.loads(base64.urlsafe_b64decode(pad(payload))) == {"iat": 1_699_999_940, "exp": 1_700_000_540,
                                                                    "iss": "1234"}
    key.public_key().verify(base64.urlsafe_b64decode(pad(signature)), f"{header}.{payload}".encode(),
                            padding.PKCS1v15(), hashes.SHA256())


def test_webhook_signature():
    body = b'{"zen":"hi"}'
    good = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert verify_signature("s3cret", body, good)
    assert not verify_signature("s3cret", body + b" ", good)
    assert not verify_signature("other", body, good)
    assert not verify_signature("s3cret", body, None)
    assert not verify_signature(None, body, good)


def test_git_token_never_in_argv():
    env = git_auth_env("ghs_TOKEN")
    assert "ghs_TOKEN" not in json.dumps(env)  # base64 in an env var, not in argv
    assert base64.b64decode(env["GIT_CONFIG_VALUE_0"].split()[-1]) == b"x-access-token:ghs_TOKEN"


def test_repo_from_remote():
    assert repo_from_remote("git@github.com:acme/web.git") == "acme/web"
    assert repo_from_remote("https://github.com/acme/api") == "acme/api"
    assert repo_from_remote("https://gitlab.com/acme/api") is None


# -- secrets & config ----------------------------------------------------------------


def test_env_parsing_and_encryption(tmp_path):
    from mas.host import Host

    env = parse_env('# comment\nexport A=1\nB="two words"\nC=\'x"y\'\n\nDATABASE_URL=postgres://u:p@h/db\n')
    assert env == {"A": "1", "B": "two words", "C": 'x"y', "DATABASE_URL": "postgres://u:p@h/db"}
    with pytest.raises(EnvError):
        parse_env("not a pair")
    host = Host(tmp_path)
    fernet = load_fernet(host, "/etc/mas/secret.key")
    token = encrypt_env(fernet, env)
    assert "postgres" not in token
    assert decrypt_env(load_fernet(host, "/etc/mas/secret.key"), token) == env
    assert systemd_env_file({"C": 'x"y', "D": "a\\b"}) == 'C="x\\"y"\nD="a\\\\b"\n'
    with pytest.raises(EnvError):
        systemd_env_file({"X": "multi\nline"})


def test_save_section_keeps_the_rest(tmp_path):
    from mas.host import Host

    host = Host(tmp_path)
    host.write_text("/etc/mas/config.toml",
                    "[server]\nport = 7070\n\n[github]\napp_id = 1\n\n[scan]\nhide_os_daemons = false\n")
    save_section(host, "github", {"app_id": 42, "app_slug": "mas-test", "webhook_secret": 'a"b'})
    cfg = load_config(host)
    assert (cfg.port, cfg.hide_os_daemons) == (7070, False)
    assert (cfg.github_app_id, cfg.github_app_slug, cfg.github_webhook_secret) == (42, "mas-test", 'a"b')
    assert any(p.name.startswith("config.toml.mas-bak-") for p in (tmp_path / "etc/mas").iterdir())


def test_validation():
    validate_app("web", "acme/web", "main", "web.example.com", "nextjs")
    for bad in [("Web", "acme/web", "main", None, "node"), ("web", "acme", "main", None, "node"),
                ("web", "acme/web", "../x", None, "node"), ("web", "acme/web", "main", "not a domain", "node"),
                ("web", "acme/web", "main", None, "unknown")]:
        with pytest.raises(DeployError):
            validate_app(*bad)


def test_templates():
    vhost = templates.vhost("web", "web.example.com", templates.proxy_body(7100, "/srv/mas/pages"), https=True)
    assert "proxy_pass http://127.0.0.1:7100;" in vhost and "/etc/letsencrypt/live/web.example.com/" in vhost
    assert "return 301 https://$host$request_uri;" in vhost
    assert "error_page 502 503 504 =503 /__mas/status.html;" in vhost  # restart gap shows the status page
    placeholder = templates.vhost("web", "web.example.com", templates.placeholder_body("/srv/mas/pages", "deploying"),
                                  https=False)
    assert "return 503;" in placeholder and "alias /srv/mas/pages/deploying.html;" in placeholder
    assert "Deploying" in templates.status_page("deploying")
    assert "ssl_certificate" not in templates.vhost("web", "web.example.com", templates.static_body("/x"), https=False)
    assert templates.systemd_quote('gunicorn -b "127.0.0.1:$PORT" 50%') == \
        '/bin/sh -c "exec gunicorn -b \\"127.0.0.1:$PORT\\" 50%%"'


# -- pipeline ----------------------------------------------------------------------------


class FakeGitHub:
    def __init__(self, shas):
        self.shas = list(shas)

    def token(self, installation_id):
        return "ghs_secret_token"

    def installation_for(self, repo):
        return 99

    def commit(self, installation_id, repo, ref):
        return {"sha": self.shas[0], "message": f"commit {self.shas[0][:3]}", "author": "Alice"}


@pytest.fixture
def env(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    config = Config(apps_dir="/srv/mas/apps", keep_releases=2, healthcheck_timeout=1,
                    secret_key_path="/etc/mas/secret.key")
    gh = FakeGitHub([SHA1])
    health = {"ok": True}
    calls: list = []

    def on_stream(argv, cwd, env_vars):
        calls.append((argv, env_vars))
        if argv[:2] == ["git", "clone"]:
            dest = Path(argv[-1])
            dest.mkdir(parents=True)
            (dest / "package.json").write_text(json.dumps({"dependencies": {"next": "15"},
                                                           "scripts": {"build": "next build"}}))
            (dest / "package-lock.json").write_text("{}")

    host.stream_hooks.append(on_stream)
    host._commands = {"git -C * rev-parse HEAD": {"output": SHA1}, **host._commands, "*": {"returncode": 0}}

    def set_sha(sha):
        gh.shas = [sha]
        host._commands["git -C * rev-parse HEAD"] = {"output": sha}

    dns: dict[str, list[str]] = {}  # names that resolve differently; every other one points to 203.0.113.10
    deployer = Deployer(host, config, db, lambda: gh,
                        health_check=lambda url, h, t: (health["ok"], "HTTP 200" if health["ok"] else "refused"),
                        resolver=lambda name: dns.get(name, ["203.0.113.10"]))
    fernet = load_fernet(host, config.secret_key_path)
    db.create_app("web", name="web", repo="acme/web", branch="main", installation_id=99,
                  domain="web.example.com", type="nextjs", port=7100,
                  env=encrypt_env(fernet, {"API_KEY": "s3cr3t"}))
    return {"host": host, "db": db, "config": config, "gh": gh, "deployer": deployer, "health": health,
            "calls": calls, "set_sha": set_sha, "dns": dns}


def deploy_once(env, sha):
    env["set_sha"](sha)
    rid = env["db"].create_release("web", "manual", "test")
    return rid, env["deployer"].run(rid)


def test_load_balanced_instances_and_backends(env):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    checked = []
    deployer.health_check = lambda url, h, t: (checked.append(url) or True, "HTTP 200")
    db.update_app("web", extra_ports=json.dumps([7101, 7102]), backends=json.dumps(["10.0.0.12:3000"]))
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()

    for unit, port in (("mas-app-web.service", 7100), ("mas-app-web.2.service", 7101),
                       ("mas-app-web.3.service", 7102)):
        assert f"-p {port}" in host.read_text(f"/etc/systemd/system/{unit}")
    restarts = [a[-1] for a in host.executed if a[:2] == ["systemctl", "restart"]]
    assert restarts[-3:] == ["mas-app-web.service", "mas-app-web.2.service", "mas-app-web.3.service"]
    assert {"http://127.0.0.1:7100/", "http://127.0.0.1:7101/", "http://127.0.0.1:7102/"} <= set(checked)
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert vhost.index("upstream mas_app_web {") < vhost.index("server {")
    for server in ("127.0.0.1:7100", "127.0.0.1:7101", "127.0.0.1:7102", "10.0.0.12:3000"):
        assert f"server {server} max_fails=2 fail_timeout=10s;" in vhost
    assert "proxy_pass http://mas_app_web;" in vhost and "proxy_next_upstream error timeout" in vhost
    assert 7101 in used_ports(host, db) and 7102 in used_ports(host, db)

    # scale back down: extra units go away, the vhost proxies straight to the app again
    db.update_app("web", extra_ports="[]", backends="[]")
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()
    assert not host.exists("/etc/systemd/system/mas-app-web.2.service")
    assert not host.exists("/etc/systemd/system/mas-app-web.3.service")
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert "upstream mas_app" not in vhost and "proxy_pass http://127.0.0.1:7100;" in vhost


def test_backends_are_validated():
    assert validate_backends([" 10.0.0.2:3000", "node-b.lan:8080", "[fd00::2]:80", "", "10.0.0.2:3000"]) == [
        "10.0.0.2:3000", "node-b.lan:8080", "[fd00::2]:80"]
    for bad in ("10.0.0.2", "10.0.0.2:0", "10.0.0.2:70000", "a b:80", "x;y:80", "http://x:80"):
        with pytest.raises(DeployError):
            validate_backends([bad])


def test_managed_deploy_end_to_end(env):
    host, db, config, deployer, calls = env["host"], env["db"], env["config"], env["deployer"], env["calls"]
    rid, ok = deploy_once(env, SHA1)
    log = deployer.log_path("web", rid).read_text()
    assert ok, log
    release = db.get_release(rid)
    assert release["status"] == "live" and release["sha"] == SHA1
    assert db.get_app("web")["current_release"] == rid

    paths = app_paths(config, "web")
    assert host.readlink(paths.current) == f"{paths.releases}/{SHA1}"

    unit = host.read_text("/etc/systemd/system/mas-app-web.service")
    assert "User=mas-web" in unit and "next start -H 127.0.0.1 -p 7100" in unit
    assert "WorkingDirectory=/srv/mas/apps/web/current" in unit
    assert host.read_text("/etc/mas/apps/web.env") == 'API_KEY="s3cr3t"\n'

    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert "server_name web.example.com;" in vhost and "proxy_pass http://127.0.0.1:7100;" in vhost
    assert host.exists("/etc/nginx/sites-enabled/mas-app-web.conf")
    assert "map $http_upgrade" in host.read_text("/etc/nginx/conf.d/00-mas-maps.conf")

    argvs = [a for a, _ in calls]
    assert ["runuser", "-u", "mas-web", "--", "npm", "ci", "--no-audit", "--no-fund"] in argvs
    assert ["runuser", "-u", "mas-web", "--", "npm", "run", "build"] in argvs
    assert any("certonly" in a and "web.example.com" in a for a in argvs)
    assert ["systemctl", "restart", "mas-app-web.service"] in host.executed
    assert ["nginx", "-t"] in host.executed
    # the token reaches git through the environment only, and never the log
    clone_argv, clone_env = next(c for c in calls if c[0][:2] == ["git", "clone"])
    assert "ghs_secret_token" not in " ".join(clone_argv) and "GIT_CONFIG_VALUE_0" in clone_env
    assert "ghs_secret_token" not in log and "s3cr3t" not in log
    build_env = next(e for a, e in calls if a[-2:] == ["run", "build"])
    assert build_env["API_KEY"] == "s3cr3t"


def test_first_deploy_serves_a_status_page_then_the_app(env):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    written = []
    original = host.write_text

    def spy(path, content, mode=0o644):
        if path.endswith("mas-app-web.conf"):
            written.append(content)
        original(path, content, mode)

    host.write_text = spy
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    # placeholder first (before the build), then the real proxy vhost
    assert "return 503;" in written[0] and "deploying.html" in written[0]
    assert "proxy_pass http://127.0.0.1:7100;" in written[-1]
    assert "Deploying" in host.read_text("/srv/mas/pages/deploying.html")
    log = deployer.log_path("web", rid).read_text()
    assert log.index("Preparing web.example.com") < log.index("Building")


def test_failed_first_deploy_shows_unavailable_page(env):
    host, db = env["host"], env["db"]
    env["health"]["ok"] = False
    rid, ok = deploy_once(env, SHA1)
    assert not ok
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert "unavailable.html" in vhost and "proxy_pass" not in vhost


def test_failed_health_check_rolls_back(env):
    host, db, config, deployer = env["host"], env["db"], env["config"], env["deployer"]
    first, _ = deploy_once(env, SHA1)
    env["health"]["ok"] = False
    second, ok = deploy_once(env, SHA2)
    assert not ok
    assert db.get_release(second)["status"] == "failed"
    assert "health check failed" in db.get_release(second)["error"]
    assert host.readlink(app_paths(config, "web").current).endswith(SHA1)
    assert db.get_release(first)["status"] == "live"
    assert "Rolling back" in deployer.log_path("web", second).read_text()
    # nothing answers at all: the error says the site is down, not only that the new release failed
    assert "the previous release does not answer either" in db.get_release(second)["error"]
    # the new release fails its check, the previous one answers again once restarted: said in the log
    answers = iter([(False, "HTTP 500"), (True, "HTTP 200")])
    deployer.health_check = lambda url, h, t: next(answers)
    third, ok = deploy_once(env, SHA2)
    assert not ok and "does not answer either" not in db.get_release(third)["error"]
    assert "the previous release answers again" in deployer.log_path("web", third).read_text()


def test_rollback_and_pruning(env):
    host, db, config, deployer = env["host"], env["db"], env["config"], env["deployer"]
    r1, _ = deploy_once(env, SHA1)
    r2, _ = deploy_once(env, SHA2)
    assert db.get_release(r1)["status"] == "superseded"

    rid = db.create_release("web", "rollback", "test", SHA1)
    db.update_release(rid, path=db.get_release(r1)["path"])
    assert deployer.run(rid)
    assert host.readlink(app_paths(config, "web").current).endswith(SHA1)
    assert db.get_release(rid)["status"] == "live" and db.get_release(r2)["status"] == "superseded"

    # keep_releases=2: the two most recent releases are SHA3 and the rollback to SHA1
    deploy_once(env, SHA3)
    assert sorted(host.listdir(app_paths(config, "web").releases)) == sorted([SHA1, SHA3])
    assert db.get_release(r2)["path"] is None


def test_nginx_test_failure_restores_and_fails(env):
    host, db = env["host"], env["db"]
    host._commands = {"nginx -t": {"returncode": 1, "stderr": "emerg: broken"}, **host._commands}
    rid, ok = deploy_once(env, SHA1)
    assert not ok and "nginx -t failed" in db.get_release(rid)["error"]
    assert not host.exists("/etc/nginx/sites-available/mas-app-web.conf")
    assert not host.exists("/etc/nginx/sites-enabled/mas-app-web.conf")
    assert ["systemctl", "reload", "nginx"] not in host.executed


def test_refuses_a_domain_served_by_another_vhost(env):
    db = env["db"]
    db.update_app("web", domain="blog.example.com")
    rid, ok = deploy_once(env, SHA1)
    assert not ok and "already served by /etc/nginx/sites-enabled/blog" in db.get_release(rid)["error"]


def test_python_app_requires_start_command(env):
    db = env["db"]
    db.update_app("web", type="python")
    rid, ok = deploy_once(env, SHA1)
    assert not ok and "start command" in db.get_release(rid)["error"]


def test_adopted_app_updates_in_place(env):
    from mas.correlator import scan

    host, db, deployer, calls = env["host"], env["db"], env["deployer"], env["calls"]
    services = {s.id: s for s in scan(host).services}
    deployer.find_service = services.get
    host._commands = {"*git -C * status --porcelain*": {"output": ""}, **host._commands}
    db.create_app("webapp", name="web", repo="acme/web", branch="production", installation_id=99, type="nextjs",
                  port=3000, mode="adopted", service_id="app.example.com", path="/home/alice/apps/web")
    env["set_sha"](SHA2)
    rid = db.create_release("webapp", "push", "github:alice", SHA2)
    assert not deployer.run(rid)  # a folder of root: its repository's scripts would build as root
    assert "belongs to root" in db.get_release(rid)["error"]

    from mas.collectors.processes import load_users
    alice = next(u.uid for u in load_users(host).values() if u.name == "alice")
    host.owner_uid = lambda path: alice
    calls.clear()
    rid = db.create_release("webapp", "push", "github:alice", SHA2)
    assert deployer.run(rid), deployer.log_path("webapp", rid).read_text()
    argvs = [a for a, _ in calls]
    assert any(a[-3:] == ["reset", "--hard", "FETCH_HEAD"] for a in argvs)
    # the token is used by root, in a clean folder; alice's git only fetches from that folder, with no token
    with_token = [a for a, e in calls if any("AUTHORIZATION" in str(v).upper() for v in (e or {}).values())]
    assert with_token and all(a[0] == "git" and "runuser" not in a for a in with_token)
    assert any(a[:4] == ["runuser", "-u", "alice", "--"] and "fetch" in a and "/.fetch-webapp-" in " ".join(a)
               for a in argvs)
    assert any(a[-2:] == ["restart", "web"] for a in host.executed)  # pm2 restart through the allow-list
    assert not host.exists("/srv/mas/apps/webapp")  # nothing reinstalled

    # the commit brings a file the folder holds untracked (a local config): never overwritten
    host._commands = {"*git -C * ls-files -z --others*": {"output": "config.local.php\0uploads/a.png\0"},
                      "*git -C * ls-tree -r -z --name-only FETCH_HEAD*": {"output": "index.php\0config.local.php\0"},
                      **host._commands}
    calls.clear()
    rid = db.create_release("webapp", "push", "github:alice", SHA2)
    assert not deployer.run(rid)
    assert "config.local.php" in db.get_release(rid)["error"] and "uploads" not in db.get_release(rid)["error"]
    assert not any(a[-3:] == ["reset", "--hard", "FETCH_HEAD"] for a, _ in calls)
    del host._commands["*git -C * ls-files -z --others*"]

    host._commands["*git -C * status --porcelain*"] = {"output": " M package.json\n"}
    rid = db.create_release("webapp", "push", "github:alice", SHA2)
    assert not deployer.run(rid)
    assert "uncommitted changes" in db.get_release(rid)["error"]

    # the user swaps the folder for a link to another site's checkout: never reset nor built there
    import shutil
    real = host.real("/home/alice/apps/web")
    shutil.copytree(real, host.real("/home/alice/apps/other"))
    shutil.rmtree(real)
    real.symlink_to(host.real("/home/alice/apps/other"))
    rid = db.create_release("webapp", "push", "github:alice", SHA2)
    assert not deployer.run(rid)
    assert "symbolic link" in db.get_release(rid)["error"]


# -- API: webhook & apps ----------------------------------------------------------------


@pytest.fixture
def api(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    host._commands["*"] = {"returncode": 0}
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password("correct horse battery"))
    config = Config(cookie_secure=False, github_app_id=1, github_webhook_secret="hooksecret",
                    secret_key_path="/etc/mas/secret.key")
    app = create_app(host, config, db, background=False)
    queued: list = []
    app.state.deployer.enqueue = lambda app_id, trigger, actor, sha=None, rollback_to=None: \
        queued.append((app_id, trigger, sha)) or 1
    client = TestClient(app)
    csrf = client.post("/api/login", json={"username": "admin", "password": "correct horse battery"}).json()["csrf"]
    return client, db, queued, {"X-CSRF-Token": csrf}


def signed(body: dict, secret="hooksecret"):
    raw = json.dumps(body).encode()
    return raw, "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def test_webhook_requires_valid_signature(api):
    client, *_ = api
    raw, sig = signed({"zen": "hi"})
    assert client.post("/api/github/webhook", content=raw, headers={"X-GitHub-Event": "ping"}).status_code == 401
    forged = "sha256=" + "0" * 64
    r = client.post("/api/github/webhook", content=raw, headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": forged})
    assert r.status_code == 401
    r = client.post("/api/github/webhook", content=raw, headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": sig})
    assert r.status_code == 200 and r.json()["pong"]


def test_push_deploys_matching_apps(api):
    client, db, queued, _ = api
    db.create_app("web", name="web", repo="Acme/Web", branch="main", type="nextjs", port=7100)
    db.create_app("web-staging", name="s", repo="acme/web", branch="staging", type="nextjs", port=7101)
    db.create_app("manual", name="m", repo="acme/web", branch="main", type="nextjs", port=7102, auto_deploy=0)
    push = {"ref": "refs/heads/main", "after": SHA1, "repository": {"full_name": "acme/web"},
            "pusher": {"name": "alice"}}
    raw, sig = signed(push)
    r = client.post("/api/github/webhook", content=raw, headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": sig})
    assert r.json()["deployed"] == ["web"]
    assert queued == [("web", "push", SHA1)]
    raw, sig = signed({**push, "ref": "refs/tags/v1"})
    client.post("/api/github/webhook", content=raw, headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": sig})
    assert len(queued) == 1


def test_scaling_api(api):
    client, db, queued, h = api
    db.create_app("web", name="web", repo="acme/web", branch="main", type="nextjs", port=7100)
    db.create_app("site", name="s", repo="acme/site", branch="main", type="static")
    r = client.put("/api/apps/web/scaling", json={"instances": 3, "backends": ["10.0.0.12:3000"]}, headers=h)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["instances"] == 3 and len(set(data["instance_ports"])) == 3 and data["instance_ports"][0] == 7100
    assert data["backends"] == ["10.0.0.12:3000"] and queued[-1][:2] == ("web", "manual")
    ports = data["instance_ports"]
    r = client.put("/api/apps/web/scaling", json={"instances": 2, "backends": []}, headers=h)
    assert r.json()["instance_ports"] == ports[:2]  # scaling down keeps the existing ports
    assert client.put("/api/apps/web/scaling", json={"instances": 1, "backends": ["nope"]}, headers=h).status_code == 400
    assert client.put("/api/apps/web/scaling", json={"instances": 99}, headers=h).status_code == 422
    assert client.put("/api/apps/site/scaling", json={"instances": 2}, headers=h).status_code == 400


def test_create_app_and_env_api(api):
    client, db, queued, h = api
    body = {"id": "web", "repo": "acme/web", "branch": "main", "installation_id": 9, "domain": "Web.Example.com",
            "type": "nextjs", "env": "API_KEY=abc\n"}
    r = client.post("/api/apps", json=body, headers=h)
    assert r.status_code == 200, r.text
    created = r.json()
    assert created["domain"] == "web.example.com" and 7100 <= created["port"] <= 7999
    assert "env" not in created and created["has_env"]
    assert queued == [("web", "create", None)]
    assert "abc" not in (db.get_app("web")["env"] or "")
    assert client.get("/api/apps/web/env").json()["text"] == "API_KEY=abc\n"
    assert client.post("/api/apps", json=body, headers=h).status_code == 409
    bad = {**body, "id": "py", "type": "python"}
    assert "start command" in client.post("/api/apps", json=bad, headers=h).json()["detail"]
    assert client.put("/api/apps/web/env", json={"text": "oops"}, headers=h).status_code == 400


# -- health checks (phase 2.5) ------------------------------------------------------


def _cert_pem(name: str, expires: datetime) -> bytes:
    from cryptography import x509
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(1).not_valid_before(expires - timedelta(days=90)).not_valid_after(expires)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM)


def test_certificate_checks(tmp_path):
    from mas.collectors import ScanContext
    from mas.collectors import nginx as nginx_collector

    host = FixtureHost(server.build(tmp_path / "srv"))
    now = datetime.now(timezone.utc)

    def lineage(name, conf, expires):
        host.write_text(f"/etc/letsencrypt/renewal/{name}.conf", conf)
        host.write_text(f"/etc/letsencrypt/live/{name}/fullchain.pem", _cert_pem(name, expires).decode())
        host.write_text(f"/etc/letsencrypt/live/{name}/cert.pem", "x")

    host.symlinks.add("cert.pem")
    lineage("app.example.com", "authenticator = nginx\n", now + timedelta(days=80))
    lineage("mail.example.com", "authenticator = standalone\npre_hook = systemctl stop nginx\n"
                                "post_hook = systemctl start nginx\n", now + timedelta(days=70))
    lineage("old.example.com", "authenticator = webroot\nwebroot_path = /var/www/letsencrypt,\n",
            now - timedelta(days=3))
    host.write_text("/etc/letsencrypt/renewal/gone.example.com.conf", "authenticator = nginx\n")

    sites = nginx_collector.collect(ScanContext(host))
    checks = {(c.level, c.title) for c in check_certificates(host, sites, load_lineages(host), now)}
    assert ("warning", "mail.example.com: renewal stops nginx") in checks
    assert ("warning", "old.example.com: expired") in checks  # not used by nginx -> warning only
    assert ("info", "old.example.com: not used by any enabled site") in checks
    assert ("warning", "old.example.com: webroot missing") in checks
    assert ("error", "gone.example.com: renewal config without certificate") in checks
    assert not any(t.startswith("app.example.com") for _, t in checks)

    host.symlinks.discard("cert.pem")
    checks = {(c.level, c.title) for c in check_certificates(host, sites, load_lineages(host), now)}
    assert ("error", "app.example.com: broken certbot lineage") in checks


def test_nginx_outside_systemd_and_missing_cert(tmp_path):
    from mas.collectors import ScanContext
    from mas.collectors import nginx as nginx_collector
    from mas.collectors import ports

    host = FixtureHost(server.build(tmp_path / "srv"))
    host._commands = {"systemctl show nginx -p MainPID --value": {"output": "4242\n"},
                      "nginx -t": {"returncode": 0}, **host._commands}
    ctx = ScanContext(host)
    sites, sockets = nginx_collector.collect(ctx), ports.collect(ctx)
    titles = {c.title for c in check_nginx(host, sites, sockets)}
    assert "nginx runs outside systemd" in titles
    assert not any("certificate file missing" in t for t in titles)

    host.real("/etc/letsencrypt/live/blog.example.com/fullchain.pem").unlink()
    host._commands["systemctl show nginx -p MainPID --value"] = {"output": "1100\n"}
    titles = {c.title for c in check_nginx(host, sites, sockets)}
    assert "blog.example.com: certificate file missing" in titles
    assert "nginx runs outside systemd" not in titles


def test_dns_checks():
    table = {"a.example.com": ["93.184.216.34"], "b.example.com": ["93.184.216.34"],
             "moved.example.com": ["216.198.79.1"], "gone.example.com": []}
    titles = {c.title for c in check_dns(set(table) | {"*.wild.example.com"}, None, resolver=lambda n: table[n])}
    assert titles == {"moved.example.com points elsewhere", "gone.example.com does not resolve"}


def test_nextjs_static_export_is_served_by_nginx(env):
    host, db, config, deployer = env["host"], env["db"], env["config"], env["deployer"]
    host.write_text("/etc/group", "root:x:0:\nwww-data:x:33:\nmas-web:x:990:\n")
    served = []

    def on_stream(argv, cwd, env_vars):
        if argv[-2:] == ["run", "build"]:  # `output: 'export'` writes out/ and has no server
            host.makedirs(f"{cwd}/out")
            host.write_text(f"{cwd}/out/index.html", "<h1>hi</h1>")

    host.stream_hooks.append(on_stream)
    deployer.health_check = lambda url, h, t: (served.append((url, h)) or True, "HTTP 200")
    rid, ok = deploy_once(env, SHA1)
    log = deployer.log_path("web", rid).read_text()
    assert ok, log
    assert "static export" in log
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert "root /srv/mas/apps/web/current/out;" in vhost and "proxy_pass" not in vhost
    assert not host.exists("/etc/systemd/system/mas-app-web.service")
    assert served == [("http://127.0.0.1/", "web.example.com")]
    # nginx reads out/: once it exists, the release gets nginx's group (closed again after the build)
    from mas.deploy import app_user
    user, rel = app_user("web"), host.real(f"/srv/mas/apps/web/releases/{SHA1}")
    assert ["chown", "-h", f"{user}:www-data", str(rel)] in host.executed


def test_nextjs_standalone_build_starts_its_own_small_server(env):
    host, deployer = env["host"], env["deployer"]
    ran = []

    def on_stream(argv, cwd, env_vars):
        ran.append(argv)
        if argv[-2:] == ["run", "build"]:  # output: "standalone"
            host.makedirs(f"{cwd}/.next/standalone")
            host.write_text(f"{cwd}/.next/standalone/server.js", "// next")
            host.makedirs(f"{cwd}/public")

    host.stream_hooks.append(on_stream)
    deployer.health_check = lambda url, h, t: (True, "HTTP 200")
    rid, ok = deploy_once(env, SHA1)
    log = deployer.log_path("web", rid).read_text()
    assert ok, log
    unit = host.read_text("/etc/systemd/system/mas-app-web.service")
    assert "/srv/mas/apps/web/current/.next/standalone/server.js" in unit and "next start" not in unit
    assert '"PORT=7100"' in unit and '"HOSTNAME=127.0.0.1"' in unit
    assert ["cp", "-a", ".next/static", ".next/standalone/.next/"] in [a[-4:] for a in ran]
    assert ["cp", "-a", "public", ".next/standalone/"] in [a[-4:] for a in ran]


def test_node_app_runs_its_start_script_without_npm(env):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    db.update_app("web", type="node")

    def scripts(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "package.json").write_text(json.dumps({"scripts": {"start": "node server.js"}}))

    host.stream_hooks.append(scripts)
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    unit = host.read_text("/etc/systemd/system/mas-app-web.service")
    assert 'ExecStart=/bin/sh -c "exec node server.js"' in unit  # no npm process kept around the app
    assert '"PATH=/srv/mas/apps/web/current/node_modules/.bin:' in unit
    assert 'Environment="MALLOC_ARENA_MAX=2"' in unit


def test_every_instance_unit_gets_its_own_port_env(env):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    deployer.health_check = lambda url, h, t: (True, "HTTP 200")
    db.update_app("web", extra_ports=json.dumps([7101, 7102]))
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    for unit, port in (("mas-app-web.service", 7100), ("mas-app-web.2.service", 7101),
                       ("mas-app-web.3.service", 7102)):
        text = host.read_text(f"/etc/systemd/system/{unit}")
        assert f'Environment="PORT={port}" "HOST=127.0.0.1"' in text
        assert text.count("PORT=") == 1  # no other instance's port
        assert "EnvironmentFile=-/etc/mas/apps/web.env" in text  # user variables stay available


def test_redeploy_targets_skip_services_and_busy_apps(env):
    db, deployer = env["db"], env["deployer"]
    db.create_app("blog", name="blog", repo="acme/blog", branch="main", type="static")
    db.create_app("mc", name="mc", repo="", branch="", type="unknown", mode="stack")
    assert deployer.redeploy_targets() == ["blog", "web"]
    db.create_release("blog", "manual", "test")  # queued
    assert deployer.redeploy_targets() == ["web"]


def _replacing_app(env):
    host, db = env["host"], env["db"]
    svc = next(s for s in Scanner(host, env["config"], db).refresh().services if s.id == "docs.example.com")
    domain, aliases, files = replacement_plan(host, svc, db.list_apps())
    db.create_app("docs", name="docs", repo="acme/docs", branch="main", installation_id=99, domain=domain,
                  type="static", mode="managed", aliases=json.dumps(aliases),
                  replaces=json.dumps({"service_id": svc.id, "files": files}))
    written = []
    original = host.write_text

    def spy(path, content, mode=0o644):
        if path.endswith("mas-app-docs.conf"):
            written.append(content)
        original(path, content, mode)

    host.write_text = spy
    return written


def test_an_app_replaces_a_site_without_a_gap(env):
    host, db, deployer, calls = env["host"], env["db"], env["deployer"], env["calls"]
    old = host.read_text("/etc/nginx/conf.d/docs.conf")
    written = _replacing_app(env)
    rid = db.create_release("docs", "create", "test")
    assert deployer.run(rid), deployer.log_path("docs", rid).read_text()
    assert not any("deploying.html" in w or "unavailable.html" in w for w in written)  # the old site served meanwhile
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-docs.conf")
    assert "server_name docs.example.com doc.example.com;" in vhost
    assert not host.exists("/etc/nginx/conf.d/docs.conf")
    kept = host.listdir("/var/lib/mas/backups/nginx")
    assert len(kept) == 1 and host.read_text(f"/var/lib/mas/backups/nginx/{kept[0]}") == old
    app = db.get_app("docs")
    assert app["replaces"] is None and json.loads(app["aliases"]) == ["doc.example.com"]
    certbot = next(a for a, _ in calls if "certonly" in a)
    assert certbot[-4:] == ["-d", "docs.example.com", "-d", "doc.example.com"] and "--expand" in certbot


def test_a_name_without_dns_waits_for_the_next_certificate(env):
    host, db, deployer, calls = env["host"], env["db"], env["deployer"], env["calls"]
    db.set_setting("dns_ipv4", "203.0.113.10")
    db.update_app("web", domain="klarfi.com", aliases=json.dumps(["www.klarfi.com"]))
    env["dns"]["www.klarfi.com"] = []
    rid, ok = deploy_once(env, SHA1)
    log = deployer.log_path("web", rid).read_text(encoding="utf-8")
    assert ok, log
    assert "✓ klarfi.com: valid configuration" in log
    assert "✗ www.klarfi.com: no DNS record, add CNAME www → klarfi.com." in log
    certbot = next(a for a, _ in calls if "certonly" in a)
    assert certbot[-2:] == ["-d", "klarfi.com"] and "www.klarfi.com" not in certbot
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert "server_name klarfi.com www.klarfi.com;" in vhost  # served anyway, HTTPS comes later


def test_an_alias_served_elsewhere_does_not_block_the_certificate_of_the_domain(env):
    """A new domain whose www is still parked at the registrar: Let's Encrypt refuses both names, then one passes."""
    host, db, deployer, calls = env["host"], env["db"], env["deployer"], env["calls"]
    db.set_setting("dns_ipv4", "203.0.113.10")
    db.update_app("web", domain="klarfi.com", aliases=json.dumps(["www.klarfi.com"]))
    env["dns"]["www.klarfi.com"] = ["198.51.100.7"]
    host._commands = {"* -d www.klarfi.com": {"returncode": 1, "stderr": "Certbot failed to authenticate some "
                      "domains: too many failed authorizations (5) for \"www.klarfi.com\""}, **host._commands}
    rid, ok = deploy_once(env, SHA1)
    log = deployer.log_path("web", rid).read_text(encoding="utf-8")
    assert ok, log
    asked = [[n for n in a if n.endswith("klarfi.com")] for a, _ in calls if "certonly" in a]
    assert asked[0] == ["klarfi.com", "klarfi.com", "www.klarfi.com"] and asked[1] == ["klarfi.com", "klarfi.com"]
    assert "www.klarfi.com does not point to this server, asking again without it" in log
    assert "no certificate for klarfi.com" not in log and "klarfi.com" not in deployer._cert_hold


def test_a_certificate_refused_for_good_is_not_asked_again_for_an_hour(env):
    host, db, deployer, calls = env["host"], env["db"], env["deployer"], env["calls"]
    host._commands = {"* certbot certonly *": {"returncode": 1, "stderr": "An unexpected error occurred:\nError creating "
                      "new order :: Cannot issue for \"web.example.com\": The ACME server refuses to issue a "
                      "certificate for this domain name, because it is forbidden by policy"}, **host._commands}
    rid, ok = deploy_once(env, SHA1)
    log = deployer.log_path("web", rid).read_text(encoding="utf-8")
    assert ok, log
    assert len([a for a, _ in calls if "certonly" in a]) == 1  # not retried at the end of the deploy
    assert "Let's Encrypt refuses it (forbidden by policy)" in log
    calls.clear()
    rid, ok = deploy_once(env, SHA2)
    assert ok and not [a for a, _ in calls if "certonly" in a]  # nor by the next deploy within the hour
    assert "not asked again for an hour" in deployer.log_path("web", rid).read_text(encoding="utf-8")


def test_behind_apache_a_refused_certificate_is_held_too(env):
    from mas.front import Front
    host, deployer, calls = env["host"], env["deployer"], env["calls"]
    host._commands = {"*certbot certonly --apache*": {"returncode": 1, "stderr": "Error: too many failed "
                      "authorizations recently: see https://letsencrypt.org/docs/rate-limits/"}, **host._commands}

    class Apache:
        get = staticmethod(lambda: {"server": "apache"})
        certificate = Front.certificate

    deployer.front, deployer.behind = Apache(), lambda: 8080
    log = []
    rlog = type("L", (), {"line": lambda self, t: log.append(t), "step": lambda self, t: log.append(t)})()
    app = {"id": "web", "domain": "web.example.com", "aliases": None}
    assert deployer._ensure_certificate(app, rlog) is False
    assert any("Let's Encrypt refuses it (too many failed authorizations recently" in line for line in log)
    calls.clear()
    assert deployer._ensure_certificate(app, rlog) is False
    assert not [a for a, _ in calls if "certonly" in a]


def test_the_answer_certbot_2_1_hides_is_read_in_its_log(env):
    """certbot 2.1 on Python 3.11 (Debian 12) prints "AttributeError: can't set attribute" for every ACME error."""
    host, deployer, calls = env["host"], env["deployer"], env["calls"]
    host._commands = {"* certbot certonly *": {"returncode": 1, "stderr": "An unexpected error occurred:\n"
                      "AttributeError: can't set attribute"}, **host._commands}
    host.write_text("/var/log/letsencrypt/letsencrypt.log", (
        "acme.messages.Error: urn:ietf:params:acme:error:rejectedIdentifier :: The server will not issue certificates "
        "for the identifier :: Error creating new order :: Cannot issue for \"other.example.org\": forbidden by policy\n"
        "Traceback (most recent call last):\n"
        "acme.messages.Error: urn:ietf:params:acme:error:rejectedIdentifier :: The server will not issue certificates "
        "for the identifier :: Error creating new order :: Cannot issue for \"web.example.com\": The ACME server "
        "refuses to issue a certificate for this domain name, because it is forbidden by policy\n"
        "AttributeError: can't set attribute\n"))
    rid, ok = deploy_once(env, SHA1)
    log = deployer.log_path("web", rid).read_text(encoding="utf-8")
    assert ok, log
    assert "Let's Encrypt answered: urn:ietf:params:acme:error:rejectedIdentifier" in log
    assert "Cannot issue for \"web.example.com\"" in log and "other.example.org" not in log
    assert len([a for a, _ in calls if "certonly" in a]) == 1  # held: not retried


def test_a_failed_replacement_gives_the_site_back(env):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    old = host.read_text("/etc/nginx/conf.d/docs.conf")
    _replacing_app(env)
    env["health"]["ok"] = False
    rid = db.create_release("docs", "create", "test")
    assert not deployer.run(rid)
    assert host.read_text("/etc/nginx/conf.d/docs.conf") == old  # the old site is back
    assert not host.exists("/etc/nginx/sites-enabled/mas-app-docs.conf")
    assert not host.exists("/etc/nginx/sites-available/mas-app-docs.conf")  # no "unavailable" page either
    assert db.get_app("docs")["replaces"]  # the next deploy tries again
    assert "Restoring the previous site" in deployer.log_path("docs", rid).read_text()


def test_a_node_app_with_nothing_to_start_stops_before_nginx(env):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    db.update_app("web", type="node")

    def build_only(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "package.json").write_text(json.dumps({"scripts": {"build": "node build.mjs"}}))

    host.stream_hooks.append(build_only)
    rid, ok = deploy_once(env, SHA1)
    assert not ok and "set the type to static" in db.get_release(rid)["error"]


def test_switching_an_app_to_static_removes_its_unit(env):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    deploy_once(env, SHA1)
    assert host.exists("/etc/systemd/system/mas-app-web.service")
    db.update_app("web", type="static", root_dir="")

    def index(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "index.html").write_text("<h1>hi</h1>")

    host.stream_hooks.append(index)
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()
    assert not host.exists("/etc/systemd/system/mas-app-web.service")
    assert ["systemctl", "disable", "--now", "mas-app-web.service"] in host.executed


def test_copies_on_other_servers_join_the_upstream(env):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    db.update_app("web", cluster="[1]")
    asked = []
    deployer.spread = lambda app, sha, rlog: asked.append(sha) or (lambda: ["10.0.0.2:7300"])
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    assert asked == [SHA1]
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert "server 127.0.0.1:7100" in vhost and "server 10.0.0.2:7300" in vhost
    assert json.loads(db.get_app("web")["cluster_backends"]) == ["10.0.0.2:7300"]
    # the copy is gone: the next deploy leaves it out
    deployer.spread = lambda app, sha, rlog: (lambda: [])
    rid, ok = deploy_once(env, SHA2)
    assert ok and "10.0.0.2" not in host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert db.get_app("web")["cluster_backends"] is None


def test_a_copy_listens_on_the_private_address(env):
    from mas.cluster import _GivenSource
    host, db, deployer = env["host"], env["db"], env["deployer"]
    db.update_app("web", domain=None, bind="10.0.0.2", replica_of="a", installation_id=None)
    deployer.github = lambda: None  # B has no GitHub App: A gave the commit and a clone token
    urls = []
    deployer.health_check = lambda url, h, t: urls.append(url) or (True, "HTTP 200")
    env["set_sha"](SHA1)
    rid = db.create_release("web", "cluster", "a", SHA1)
    deployer.sources[rid] = _GivenSource(SHA1, "new version", "Alice", "ghs_from_a")
    assert deployer.run(rid), deployer.log_path("web", rid).read_text()
    unit = host.read_text("/etc/systemd/system/mas-app-web.service")
    assert '"HOST=10.0.0.2"' in unit and "next start -H 10.0.0.2 -p 7100" in unit
    assert urls == ["http://10.0.0.2:7100/"]
    clone_env = next(e for a, e in env["calls"] if a[:2] == ["git", "clone"])
    assert base64.b64encode(b"x-access-token:ghs_from_a").decode() in clone_env["GIT_CONFIG_VALUE_0"]


def test_memory_limit_sleep_and_scaling_without_a_rebuild(env):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    db.update_app("web", resources=json.dumps({"memory_mb": 512, "sleep_after_min": 30}))
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    unit = host.read_text("/etc/systemd/system/mas-app-web.service")
    assert "MemoryHigh=460M\nMemoryMax=512M\n" in unit and '"NODE_OPTIONS=--max-old-space-size=384"' in unit
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert "error_page 502 503 504 = @mas_wake;" in vhost and "rewrite ^ /api/wake/web break;" in vhost
    wake = vhost[vhost.index("location @mas_wake"):]
    assert "proxy_pass http://127.0.0.1:7070;" in wake  # no URI: nginx refuses one in a named location

    log = ReleaseLog(Path(db.path).parent / "scale.log")
    clones = sum(1 for a, _ in env["calls"] if a[:2] == ["git", "clone"])
    assert deployer.scale("web", 3, log) == 3
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    ports = json.loads(db.get_app("web")["extra_ports"])
    assert len(ports) == 2 and all(f"server 127.0.0.1:{p}" in vhost for p in [7100, *ports])
    assert host.exists(f"/etc/systemd/system/mas-app-web.3.service")
    assert any(a[:3] == ["systemctl", "enable", "--now"] for a in host.executed)
    assert deployer.scale("web", 1, log) == 1
    assert not host.exists("/etc/systemd/system/mas-app-web.2.service")
    assert "upstream mas_app_web" not in host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert sum(1 for a, _ in env["calls"] if a[:2] == ["git", "clone"]) == clones  # no rebuild

    db.update_app("web", resources=json.dumps({"memory_mb": 1024}))
    deployer.apply_resources("web", log)
    assert "MemoryMax=1024M" in host.read_text("/etc/systemd/system/mas-app-web.service")
    assert "@mas_wake" not in host.read_text("/etc/nginx/sites-available/mas-app-web.conf")


def test_backup_check(tmp_path):
    import os
    from mas.health import check_backups
    db = Database(tmp_path / "mas.db")
    folder = tmp_path / "bk"
    assert [c.title for c in check_backups(db, directory=str(folder))] == ["Mas has no backup yet"]
    folder.mkdir()
    fresh = folder / "mas-20261114-030000.tar.gz"
    fresh.write_bytes(b"x")
    assert check_backups(db, directory=str(folder)) == []
    old = 1_700_000_000
    os.utime(fresh, (old, old))
    (c,) = check_backups(db, now=old + 5 * 86400, directory=str(folder))
    assert c.level == "warning" and c.category == "backup" and "5 days old" in c.title


def test_a_server_without_sites_enabled_gets_its_sites_in_conf_d(env):
    """Fedora, RHEL and its rebuilds, Arch, openSUSE: no sites-available / sites-enabled."""
    from mas import deploy as deploy_mod
    host, deployer = env["host"], env["deployer"]
    host.remove("/etc/nginx/sites-enabled")
    host.remove("/etc/nginx/sites-available")
    host.makedirs("/etc/nginx/conf.d")
    try:
        assert deploy_mod.detect_layout(host) == "conf.d"
        assert deploy_mod.vhost_paths("web") == ("/etc/nginx/conf.d/mas-app-web.conf",) * 2
        deployer.health_check = lambda url, h, t: (True, "HTTP 200")
        rid, ok = deploy_once(env, SHA1)
        assert ok, deployer.log_path("web", rid).read_text()
        assert "server_name web.example.com" in host.read_text("/etc/nginx/conf.d/mas-app-web.conf")
        assert not host.is_symlink("/etc/nginx/conf.d/mas-app-web.conf") and not host.exists("/etc/nginx/sites-enabled")
        assert deployer.remove_app("web") and not host.exists("/etc/nginx/conf.d/mas-app-web.conf")
    finally:
        deploy_mod.LAYOUT["debian"] = True


def test_php_fpm_sockets_of_every_distribution(env):
    host, deployer = env["host"], env["deployer"]
    for d in ("/run/php", "/run/php-fpm"):
        host.remove(d)
    host.makedirs("/run/php-fpm")
    host.write_text("/run/php-fpm/www.sock", "")  # Fedora / RHEL
    assert deployer._fpm_socket() == "/run/php-fpm/www.sock"
    host.makedirs("/run/php")
    host.write_text("/run/php/php8.3-fpm.sock", "")  # Debian / Ubuntu first
    assert deployer._fpm_socket() == "/run/php/php8.3-fpm.sock"


def test_openrc_runs_apps_under_supervise_daemon(env):
    """On OpenRC, an app instance is an /etc/init.d script run by supervise-daemon as the app's user."""
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host._init = "openrc"
    deployer.health_check = lambda url, h, t: (True, "HTTP 200")
    db.update_app("web", type="node", extra_ports=json.dumps([7101]),
                  resources=json.dumps({"memory_mb": 512}))
    fernet = load_fernet(host, env["config"].secret_key_path)
    db.update_app("web", env=encrypt_env(fernet, {"API_KEY": "it's $(reboot) `id`"}))

    def scripts(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "package.json").write_text(json.dumps({"scripts": {"start": "node server.js --port $PORT"}}))

    host.stream_hooks.append(scripts)
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()

    assert not host.exists("/etc/systemd/system/mas-app-web.service")
    script = host.read_text("/etc/init.d/mas-app-web")
    assert script.startswith("#!/sbin/openrc-run\n") and "supervisor=supervise-daemon" in script
    assert "_mas_exec='PATH=$_MAS_PATH; export PATH; unset _MAS_PATH; for _mas_v in" in script
    assert "exec node server.js --port $PORT'" in script  # expanded by the app's shell, not by root
    assert """command_args='-c "$_mas_exec"'""" in script
    assert "command_user='mas-web:mas-web'" in script and "directory='/srv/mas/apps/web/current'" in script
    assert "\tPORT=7100\n" in script and "memory.max 512M" in script and "--max-old-space-size=384" in script
    assert "\tPORT=7101\n" in host.read_text("/etc/init.d/mas-app-web.2")
    assert "no_new_privs" not in script  # an OpenRC that would not know the option: never set

    # a recent OpenRC (its helper passes no_new_privs on): setuid programs give the app nothing
    host.write_text("/usr/libexec/rc/sh/supervise-daemon.sh", '${no_new_privs:+--no-new-privs} \\\n')
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()
    assert 'no_new_privs="yes"' in host.read_text("/etc/init.d/mas-app-web")
    assert host.real("/etc/init.d/mas-app-web").stat().st_mode & 0o777 == 0o755
    # the variables are sourced by root: single-quoted, nothing can run
    assert host.read_text("/etc/mas/apps/web.env.sh") == "_masenv_API_KEY='it'\\''s $(reboot) `id`'\n"
    assert ["rc-update", "add", "mas-app-web", "default"] in [host._argv(a) for a in host.executed]
    assert ["rc-service", "mas-app-web.2", "restart"] in [host._argv(a) for a in host.executed]

    # scaled down: the second script goes away; removed: everything does
    db.update_app("web", extra_ports="[]")
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()
    assert not host.exists("/etc/init.d/mas-app-web.2") and host.exists("/etc/init.d/mas-app-web")
    deployer.remove_app("web")
    assert not host.exists("/etc/init.d/mas-app-web") and not host.exists("/etc/mas/apps/web.env.sh")


def test_shell_env_file_refuses_odd_names():
    from mas.envcrypt import EnvError, shell_env_file
    assert shell_env_file({"A": "x'y"}) == "_masenv_A='x'\\''y'\n"
    for bad in ({"A-B": "1"}, {"1A": "1"}, {"A": "x\ny"}):
        with pytest.raises(EnvError):
            shell_env_file(bad)


def test_no_ipv6_listen_without_ipv6(tmp_path):
    """ipv6.disable=1 (or a container without IPv6): nginx refuses `listen [::]:80`, so Mas leaves it out."""
    from mas import templates
    from mas.deploy import detect_layout
    root = tmp_path / "root"
    (root / "proc/net").mkdir(parents=True)
    (root / "proc/net/tcp").write_text("")
    try:
        detect_layout(FixtureHost(tmp_path))
        assert "[::]" not in templates.vhost("a", "a.example.com", "", https=True)
        (root / "proc/net/if_inet6").write_text("")
        detect_layout(FixtureHost(tmp_path))
        assert "listen [::]:443" in templates.vhost("a", "a.example.com", "", https=True)
    finally:
        templates.IPV6["on"] = True


def test_log_formats_come_before_the_sites_and_the_old_file_moves(env):
    """conf.d is read in name order: the maps file must sort before mas-app-*.conf (Fedora, Arch, Alpine)."""
    from mas.deploy import OLD_UPGRADE_MAP_PATH, UPGRADE_MAP_PATH
    host, deployer = env["host"], env["deployer"]
    assert sorted([PurePosixPath(UPGRADE_MAP_PATH).name, "mas-app-a.conf"])[0] == "00-mas-maps.conf"
    host.write_text(OLD_UPGRADE_MAP_PATH, "# old maps\n")
    assert deployer.ensure_nginx_maps()
    assert not host.exists(OLD_UPGRADE_MAP_PATH) and "map $http_upgrade" in host.read_text(UPGRADE_MAP_PATH)
    assert not deployer.ensure_nginx_maps()  # up to date


ALPINE_NGINX = """user nginx;
include /etc/nginx/modules/*.conf;
include /etc/nginx/conf.d/*.conf;

events {
\tworker_connections 1024;
}

http {
\tinclude /etc/nginx/mime.types;
\tinclude /etc/nginx/http.d/*.conf;
}
"""


def test_confd_moves_inside_http_on_alpine_layouts():
    from mas.deploy import confd_in_http
    fixed = confd_in_http(ALPINE_NGINX)
    assert "\ninclude /etc/nginx/main.d/*.conf;\n" in fixed
    assert "http {\n    include /etc/nginx/conf.d/*.conf;\n" in fixed
    assert fixed.count("conf.d/*.conf") == 1
    assert confd_in_http(fixed) is None  # done once
    debian = "events {}\nhttp {\n    include /etc/nginx/conf.d/*.conf;\n}\n"
    assert confd_in_http(debian) is None
    assert confd_in_http("include /etc/nginx/conf.d/*.conf;\n") is None  # no http block: left alone
    arch = "events {}\nhttp {\n    include mime.types;\n}\n"  # Arch, stock Alpine without conf.d: added
    assert confd_in_http(arch) == "events {}\nhttp {\n    include /etc/nginx/conf.d/*.conf;\n    include mime.types;\n}\n"
    both = ALPINE_NGINX.replace("\tinclude /etc/nginx/mime.types;", "\tinclude conf.d/*.conf;")
    assert confd_in_http(both).count("conf.d/*.conf") == 1  # the inner include is kept, not doubled


def test_deploy_moves_the_top_level_confd_snippets_to_main_d(env, monkeypatch):
    from mas.deploy import LAYOUT, NGINX_CONF, UPGRADE_MAP_PATH
    host, deployer = env["host"], env["deployer"]
    monkeypatch.setitem(LAYOUT, "debian", False)
    host.write_text(NGINX_CONF, ALPINE_NGINX)
    host.write_text("/etc/nginx/conf.d/stream.conf", "# top-level snippet\n")
    host.write_text("/etc/nginx/conf.d/mas-realip.conf", "# ours\n")
    assert deployer.ensure_nginx_maps()
    assert "include /etc/nginx/main.d/*.conf;" in host.read_text(NGINX_CONF)
    assert host.read_text("/etc/nginx/main.d/stream.conf") == "# top-level snippet\n"
    assert not host.exists("/etc/nginx/conf.d/stream.conf")
    assert host.exists("/etc/nginx/conf.d/mas-realip.conf") and host.exists(UPGRADE_MAP_PATH)
    assert host.glob("/etc/nginx/nginx.conf.mas-bak-*")
    assert not deployer.ensure_nginx_maps()


def test_a_refused_confd_move_restores_nginx_conf(env, tmp_path, monkeypatch):
    import pytest
    from mas.deploy import LAYOUT, NGINX_CONF, DeployError, ReleaseLog
    host, deployer = env["host"], env["deployer"]
    monkeypatch.setitem(LAYOUT, "debian", False)
    host.write_text(NGINX_CONF, ALPINE_NGINX)
    host.write_text("/etc/nginx/conf.d/stream.conf", "# top-level snippet\n")
    host._commands = {"nginx -t": {"returncode": 1, "stderr": "emerg: stream here"}, **host._commands}
    rlog = ReleaseLog(tmp_path / "x.log")
    with pytest.raises(DeployError, match="nginx.conf restored"):
        deployer.place_confd_in_http(rlog)
    assert host.read_text(NGINX_CONF) == ALPINE_NGINX
    assert host.read_text("/etc/nginx/conf.d/stream.conf") == "# top-level snippet\n"
    assert not host.exists("/etc/nginx/main.d/stream.conf")
    # only a missing include (conf.d may come from another file): nginx.conf left as it was, the deploy goes on
    arch = "events {}\nhttp {\n    include mime.types;\n}\n"
    host.write_text(NGINX_CONF, arch)
    assert not deployer.place_confd_in_http(rlog)
    assert host.read_text(NGINX_CONF) == arch
    # Debian layout: never touched
    monkeypatch.setitem(LAYOUT, "debian", True)
    host.write_text(NGINX_CONF, ALPINE_NGINX)
    assert not deployer.place_confd_in_http(rlog)


def test_stock_alpine_uses_conf_d(tmp_path):
    from mas.deploy import LAYOUT, detect_layout
    saved = LAYOUT["debian"]
    try:
        (tmp_path / "root/etc/nginx/http.d").mkdir(parents=True)
        assert detect_layout(FixtureHost(tmp_path)) == "conf.d"
    finally:
        LAYOUT["debian"] = saved


def test_backup_check_asks_to_note_the_recovery_key(tmp_path):
    import json
    from mas.health import check_backups
    db = Database(tmp_path / "mas.db")
    folder = tmp_path / "bk"
    folder.mkdir()
    (folder / "mas-20261114-030000.tar.gz").write_bytes(b"x")
    db.set_setting("selfbackup:remote", json.dumps({"enabled": True, "key_sealed": "x", "key_seen": False}))
    assert [c.title for c in check_backups(db, directory=str(folder))] == \
        ["Write down the recovery key of the remote copies"]
    db.set_setting("selfbackup:remote", json.dumps({"enabled": True, "key_sealed": "x", "key_seen": True}))
    assert check_backups(db, directory=str(folder)) == []


def test_backup_check_reports_a_failed_night_and_a_failed_copy_as_errors(tmp_path, monkeypatch):
    import json
    from mas import selfbackup
    from mas.config import Config
    from mas.health import check_backups
    db = Database(tmp_path / "mas.db")
    folder = tmp_path / "bk"
    folder.mkdir()
    (folder / "mas-20261114-030000.tar.gz").write_bytes(b"x")
    monkeypatch.setattr(selfbackup, "create", lambda *a, **k: (_ for _ in ()).throw(selfbackup.SelfBackupError("disk full")))
    monkeypatch.setattr(selfbackup, "NIGHT", range(0, 24))  # whatever the hour
    assert selfbackup.nightly(db, Config(), now=1_700_000_000) is None
    (c,) = check_backups(db, directory=str(folder))
    assert c.level == "error" and c.title == "The nightly backup of Mas failed" and "disk full" in c.detail
    db.set_setting(selfbackup.FAILED, "")
    db.set_setting("selfbackup:remote", json.dumps({"enabled": True, "key_seen": True}))
    db.set_setting("selfbackup:remote:failed", "mas-x.tar.gz: the storage answered 403")
    (c,) = check_backups(db, directory=str(folder))
    assert c.level == "error" and "403" in c.detail


def test_openrc_app_variables_cannot_change_who_runs_the_app(tmp_path):
    """openrc-run sources the variables as root and then reads command_user: an app variable named command_user
    (from a repository's .env.example, say) must not make the app run as root."""
    import subprocess

    from mas import templates
    from mas.envcrypt import shell_env_file
    env_file = tmp_path / "web.env.sh"
    env_file.write_text(shell_env_file({"command_user": "root:root", "command": "/bin/evil", "_mas_exec": "id",
                                        "API": "it's $(touch pwned) `id`", "PATH": "/custom/bin:/usr/bin:/bin"}))
    script = templates.openrc_unit("web", "acme/web", "mas-web", str(tmp_path), str(env_file), 7100,
                                   "/usr/local/bin:/usr/bin:/bin", "env", str(tmp_path / "log"))
    body = script.split("\n", 1)[1]  # no #!/sbin/openrc-run here: plain sh plays openrc-run's part
    run = subprocess.run(["sh", "-c", body + """
checkpath() { :; }
start_pre
printf 'root: %s|%s|%s\\n' "$command_user" "$command" "$_mas_exec" | cut -c1-80
sh -c "$_mas_exec"
"""], capture_output=True, text=True, cwd=tmp_path)
    out = run.stdout
    assert run.returncode == 0, run.stderr
    assert "root: mas-web:mas-web|/bin/sh|PATH=$_MAS_PATH" in out  # openrc-run's own variables untouched
    child = dict(line.split("=", 1) for line in out.splitlines() if "=" in line and not line.startswith("root:"))
    assert child["API"] == "it's $(touch pwned) `id`" and child["command_user"] == "root:root"  # the app's, harmless
    assert child["PATH"] == "/custom/bin:/usr/bin:/bin" and child["PORT"] == "7100"
    assert not [k for k in child if k.startswith("_masenv_") or k == "_MAS_PATH"]
    assert not (tmp_path / "pwned").exists()


def test_a_folder_to_serve_that_is_a_symlink_out_of_the_release_is_refused(env, tmp_path):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    db.update_app("web", type="static", root_dir="public")
    outside = tmp_path / "outside"
    outside.mkdir()

    def repo(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "public").symlink_to(outside)  # committed in the repository: public -> elsewhere

    host.stream_hooks.append(repo)
    rid, ok = deploy_once(env, SHA1)
    assert not ok and "leads outside the release" in db.get_release(rid)["error"]

    host.stream_hooks[-1] = lambda argv, cwd, env_vars: argv[:2] == ["git", "clone"] and \
        (Path(argv[-1]) / "public").mkdir()
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()


def test_releases_are_closed_to_the_other_apps(env):
    """Builds run with the app's secrets: a release is readable by the app alone (0750), and by nginx's group only
    when nginx serves its files. A Next.js server is only proxied to: whatever runs as www-data (an adopted site,
    the shared PHP pool) must not read its build."""
    from mas.deploy import app_user
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host.write_text("/etc/group", "root:x:0:\nwww-data:x:33:\nmas-web:x:990:\n")
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    user = app_user("web")
    rel = host.real(f"/srv/mas/apps/web/releases/{SHA1}")
    assert ["chown", "-h", f"{user}:{user}", str(rel)] in host.executed
    assert ["chown", "-h", f"{user}:www-data", str(rel)] not in host.executed
    assert ["chmod", "750", str(rel)] in host.executed
    assert ["chmod", "755", str(rel)] not in host.executed

    db.update_app("web", type="static", root_dir="")  # nginx reads the files of a static site: its group
    host.stream_hooks.append(lambda argv, cwd, env_vars: argv[:2] == ["git", "clone"]
                             and (Path(argv[-1]) / "index.html").write_text("<h1>hi</h1>"))
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()
    rel2 = host.real(f"/srv/mas/apps/web/releases/{SHA2}")
    assert ["chown", "-h", f"{user}:www-data", str(rel2)] in host.executed


def test_web_group_follows_nginx_conf(env):
    host, deployer = env["host"], env["deployer"]
    host.write_text("/etc/group", "root:x:0:\nwww-data:x:33:\nnginx:x:101:\nhttp:x:33:\n")
    assert deployer.web_group() == "www-data"  # `user www-data;` → its primary group (gid 33)
    host.write_text("/etc/nginx/nginx.conf", "user  nginx nginx;\nevents {}\n")
    assert deployer.web_group() == "nginx"
    host.write_text("/etc/nginx/nginx.conf", "#user http;\nevents {}\n")  # Arch: no user line
    assert deployer.web_group() == "www-data"
    host.write_text("/etc/group", "root:x:0:\nhttp:x:33:\n")
    assert deployer.web_group() == "http"
    host.write_text("/etc/nginx/nginx.conf", "user ghost;\nevents {}\n")  # unknown: releases stay open
    assert deployer.web_group() is None


def test_php_fpm_layouts_of_every_distribution(tmp_path):
    from mas import phpfpm
    cases = [("/etc/php/8.2/fpm/pool.d", ("php8.2-fpm", "php-fpm8.2")),      # Debian / Ubuntu
             ("/etc/php/php-fpm.d", ("php-fpm", "php-fpm")),                 # Arch
             ("/etc/php-fpm.d", ("php-fpm", "php-fpm")),                     # Fedora / RHEL
             ("/etc/php8/fpm/php-fpm.d", ("php-fpm", "php-fpm")),            # openSUSE
             ("/etc/php83/php-fpm.d", ("php-fpm83", "php-fpm83")),           # Alpine
             ("/etc/opt/remi/php83/php-fpm.d", ("php83-php-fpm", "/opt/remi/php83/root/usr/sbin/php-fpm"))]  # Remi
    for i, (folder, (service, binary)) in enumerate(cases):
        host = FixtureHost(server.build(tmp_path / f"s{i}"))
        assert phpfpm.layout(host) is None
        host.makedirs(folder)
        lay = phpfpm.layout(host)
        assert (lay.pool_dir, lay.service, lay.binary) == (folder, service, binary), folder
        assert lay.main_conf == ("/etc/php8/fpm/php-fpm.conf" if folder.startswith("/etc/php8/") else None)
    host = FixtureHost(server.build(tmp_path / "two"))
    host.makedirs("/etc/php/8.2/fpm/pool.d")
    host.makedirs("/etc/php/8.10/fpm/pool.d")
    assert phpfpm.layout(host).service == "php8.10-fpm"  # the newest, compared as numbers


def test_php_sites_left_in_the_shared_pool_are_reported(tmp_path):
    from mas.health import check_php_pools
    host = FixtureHost(server.build(tmp_path / "s"))
    db = Database(tmp_path / "m.db")
    db.create_app("blog", name="blog", repo="a/blog", branch="main", type="php", mode="managed")
    assert check_php_pools(host, db) == []  # never deployed: nothing runs yet
    db.update_app("blog", current_release=1)
    [c] = check_php_pools(host, db)
    assert "blog" in c.detail and "php-fpm" in c.fix  # no known layout: install the packaged one
    host.makedirs("/etc/php-fpm.d")
    [c] = check_php_pools(host, db)
    assert "Deploy them again" in c.fix
    host.write_text("/etc/php-fpm.d/mas-blog.conf", "[mas-blog]\n")
    assert check_php_pools(host, db) == []


def test_a_php_app_gets_its_own_pool(env):
    """Its own user, its own socket that only nginx's group opens, its sessions; removed with the app."""
    from mas import phpfpm
    from mas.deploy import app_user
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host.write_text("/etc/group", "root:x:0:\nwww-data:x:33:\n")
    host.makedirs("/etc/php/8.2/fpm/pool.d")
    host.makedirs("/run/php")
    host.write_text("/run/php/php8.2-fpm.sock", "")
    db.update_app("web", type="php")

    def php(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "package.json").unlink()
            (Path(argv[-1]) / "index.php").write_text("<?php echo 'hi';")

    host.stream_hooks.append(php)
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    user = app_user("web")
    pool = host.read_text("/etc/php/8.2/fpm/pool.d/mas-web.conf")
    assert "[mas-web]" in pool and f"user = {user}\ngroup = {user}\n" in pool
    assert "listen = /run/mas-php-web.sock\nlisten.owner = www-data\nlisten.group = www-data\nlisten.mode = 0660" in pool
    assert "pm = ondemand" in pool and "/srv/mas/apps/web/home/php-sessions" in pool.replace(str(host.real("/")), "/") \
        or "php-sessions" in pool
    assert ["php-fpm8.2", "-t"] in host.executed and ["systemctl", "reload", "php8.2-fpm"] in host.executed
    # its variables reach getenv() through a file only its user reads (never the world-readable pool file)
    assert "php_admin_value[auto_prepend_file] = " in pool and pool.rstrip().endswith("/.home/.mas-env.php")
    assert "s3cr3t" not in pool
    # a script sent to the socket by another user of nginx's account (/tmp/x.php) is refused: the pool runs only
    # .php files under the app's folder, and keeps its temporary files there
    plain = pool.replace(str(host.real("/")).rstrip("/"), "")
    assert "security.limit_extensions = .php" in pool
    assert "php_admin_value[open_basedir] = /srv/mas/apps/web/:" in plain and "/tmp" not in plain.split("open_basedir")[1].split("\n")[0]
    assert "php_admin_value[sys_temp_dir] = /srv/mas/apps/web/.home/php-tmp" in plain
    assert host.is_dir("/srv/mas/apps/web/.home/php-tmp")
    script = host.read_text("/srv/mas/apps/web/.home/.mas-env.php")
    assert "'API_KEY' => 's3cr3t'," in script and "putenv(" in script
    assert host.real("/srv/mas/apps/web/.home/.mas-env.php").stat().st_mode & 0o777 == 0o600
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert "fastcgi_pass unix:/run/mas-php-web.sock;" in vhost and "include snippets/fastcgi-php.conf" not in vhost
    assert "include fastcgi_params;" in vhost and "$realpath_root$fastcgi_script_name" in vhost
    rel = host.real(f"/srv/mas/apps/web/releases/{SHA1}")
    assert ["chmod", "750", str(rel)] in host.executed  # its own pool: closed like every other app

    # the app's user owns .home: a link it leaves there never makes root change something else
    home = host.real("/srv/mas/apps/web/.home")
    victim = host.real("/etc/victim")
    victim.mkdir()
    (home / "php-sessions").rmdir()
    (home / "php-sessions").symlink_to(victim)
    host.executed.clear()
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()
    assert (home / "php-sessions").is_dir() and not (home / "php-sessions").is_symlink() and victim.is_dir()
    chowns = [a for a in host.executed if a[0] == "chown"]
    assert chowns and all(a[1] in ("-h", "-R") for a in chowns), chowns
    # files root makes in .home are created through open descriptors, never chowned by path
    assert not any(a[-1].startswith(str(home) + "/") for a in chowns), [a[-1] for a in chowns]
    import stat as _stat
    assert _stat.S_IMODE((home / "php-sessions").stat().st_mode) == 0o700
    env_php = home / ".mas-env.php"
    assert env_php.is_file() and not env_php.is_symlink() and _stat.S_IMODE(env_php.stat().st_mode) == 0o600

    # a hard link left at .mas-env.php is replaced, the file it pointed to is untouched
    other = host.real("/etc/victim-file")
    other.write_text("keep")
    env_php.unlink()
    os.link(other, env_php)
    mode_before = other.stat().st_mode
    rid, ok = deploy_once(env, SHA3)
    assert ok, deployer.log_path("web", rid).read_text()
    assert other.read_text() == "keep" and other.stat().st_mode == mode_before
    assert env_php.stat().st_ino != other.stat().st_ino

    # PHP-FPM refuses a pool: the previous one stays, the deploy fails
    host._commands = {"php-fpm8.2 -t": {"returncode": 1, "stderr": "ERROR: bad"}, **host._commands}
    with pytest.raises(phpfpm.FpmError):
        phpfpm.apply(host, "web", "broken")
    assert "[mas-web]" in host.read_text("/etc/php/8.2/fpm/pool.d/mas-web.conf")
    del host._commands["php-fpm8.2 -t"]

    deployer.remove_app("web")
    assert not host.exists("/etc/php/8.2/fpm/pool.d/mas-web.conf")


def test_php_without_a_known_layout_keeps_the_shared_pool(env):
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host.makedirs("/run/php")
    host.write_text("/run/php/php8.2-fpm.sock", "")
    db.update_app("web", type="php")

    def php(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "package.json").unlink()
            (Path(argv[-1]) / "index.php").write_text("<?php echo 'hi';")

    host.stream_hooks.append(php)
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    assert "fastcgi_pass unix:/run/php/php8.2-fpm.sock;" in host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert "shared pool" in deployer.log_path("web", rid).read_text()


def test_php_fpm_is_prepared_and_started_when_needed(tmp_path):
    """openSUSE ships php-fpm.conf as php-fpm.conf.default; a PHP-FPM never started gets started, not reloaded."""
    from mas import phpfpm
    host = FixtureHost(server.build(tmp_path / "s"))
    host.makedirs("/etc/php8/fpm/php-fpm.d")
    host.write_text("/etc/php8/fpm/php-fpm.conf.default", "[global]\ninclude=/etc/php8/fpm/php-fpm.d/*.conf\n")
    host._commands = {"php-fpm -t": {"returncode": 0}, "systemctl is-active php-fpm": {"returncode": 3},
                      "systemctl *": {"returncode": 0}}
    assert phpfpm.apply(host, "shop", phpfpm.pool_conf("shop", "mas-shop", "wwwrun", "www", "/tmp/s"))
    assert host.read_text("/etc/php8/fpm/php-fpm.conf").startswith("[global]")
    assert ["systemctl", "enable", "php-fpm"] in host.executed and ["systemctl", "start", "php-fpm"] in host.executed
    assert ["systemctl", "reload", "php-fpm"] not in host.executed
    host.write_text("/etc/php8/fpm/php-fpm.conf", "[global]\n; edited by the owner\n")
    host._commands["systemctl is-active php-fpm"] = {"returncode": 0}
    host.executed.clear()
    assert phpfpm.apply(host, "shop", phpfpm.pool_conf("shop", "mas-shop", "wwwrun", "www", "/tmp/s2"))
    assert "edited by the owner" in host.read_text("/etc/php8/fpm/php-fpm.conf")  # never overwritten
    assert ["systemctl", "reload", "php-fpm"] in host.executed


def test_selinux_labels_follow_every_deploy(env):
    """On SELinux, releases get their labels back after each build, and PHP-FPM may write the app's own folder."""
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host.write_text("/etc/group", "root:x:0:\nwww-data:x:33:\n")
    host.makedirs("/etc/php/8.2/fpm/pool.d")
    host.write_text("/sys/fs/selinux/enforce", "1")
    host._commands = {"restorecon *": {"returncode": 0},  # first: the fixture ends with a catch-all "*"
                      "ls -dZ *": {"output": "system_u:object_r:httpd_sys_content_t:s0 /srv/mas/apps/web/.home\n"},
                      "chcon *": {"returncode": 0}, **host._commands}
    db.update_app("web", type="php")

    def php(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "package.json").unlink()
            (Path(argv[-1]) / "index.php").write_text("<?php echo 'hi';")

    host.stream_hooks.append(php)
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    releases, home = str(host.real("/srv/mas/apps/web/releases")), str(host.real("/srv/mas/apps/web/.home"))
    assert ["restorecon", "-R", releases] in host.executed
    assert ["chcon", "-R", "-t", "httpd_sys_rw_content_t", home] in host.executed

    # the rule recorded by the installer already labels it: no chcon
    host.executed.clear()
    host._commands["ls -dZ *"] = {"output": "system_u:object_r:httpd_sys_rw_content_t:s0 /x\n"}
    rid, ok = deploy_once(env, SHA1)
    assert ok and not [a for a in host.executed if a[0] == "chcon"]

    # no SELinux: nothing run
    host.remove("/sys/fs/selinux/enforce")
    host.executed.clear()
    deploy_once(env, SHA1)
    assert not [a for a in host.executed if a[0] in ("restorecon", "chcon")]


def test_selinux_missing_tools_are_said_not_fatal(tmp_path):
    from mas import selinux
    host = FixtureHost(server.build(tmp_path / "s"))
    assert selinux.relabel(host, "/srv/mas") == [] and selinux.writable(host, "/x") == []  # SELinux off
    host.write_text("/sys/fs/selinux/enforce", "0")  # permissive still labels
    assert "restorecon is not installed" in selinux.relabel(host, "/srv/mas")[0]
    assert any("chcon failed" in p for p in selinux.writable(host, "/x"))


def test_installer_records_the_same_selinux_rule():
    from mas import selinux
    script = (Path(__file__).resolve().parent.parent / "deploy" / "install.sh").read_text()
    assert f"semanage fcontext -a -t {selinux.RW_TYPE} '{selinux.HOME_RULE}'" in script


def test_a_replayed_or_late_push_never_rolls_an_app_back(api):
    """The delivery id is not signed: a replay without it is caught by its body, and an older push (a replay after a
    restart, or a delivery that came late) by repository.pushed_at, which is."""
    client, db, queued, _ = api
    db.create_app("web", name="web", repo="acme/web", branch="main", type="nextjs", port=7100)
    old = {"ref": "refs/heads/main", "after": SHA1, "repository": {"full_name": "acme/web", "pushed_at": 1000},
           "pusher": {"name": "alice"}}
    new = {**old, "after": "b" * 40, "repository": {"full_name": "acme/web", "pushed_at": 2000}}

    def send(payload, delivery=None):
        raw, sig = signed(payload)
        headers = {"X-GitHub-Event": "push", "X-Hub-Signature-256": sig}
        if delivery:
            headers["X-GitHub-Delivery"] = delivery
        return client.post("/api/github/webhook", content=raw, headers=headers)

    assert send(old, "d-1").json()["deployed"] == ["web"]
    assert send(old, "d-1").status_code == 409
    assert send(old).status_code == 409 and send(old, "forged-id").status_code == 409  # same body: same delivery
    assert send(new, "d-2").json()["deployed"] == ["web"]
    assert queued == [("web", "push", SHA1), ("web", "push", "b" * 40)]

    # after a restart (nothing in memory) the old push, even re-signed with another id, is older: ignored
    stale = {**old, "commits": []}  # a different body, still pushed_at 1000
    r = send(stale, "d-3")
    assert r.status_code == 200 and r.json()["deployed"] == [] and "older" in r.json()["ignored"]
    assert len(queued) == 2
    # another branch keeps its own order
    db.create_app("web-staging", name="s", repo="acme/web", branch="staging", type="nextjs", port=7101)
    staging = {**old, "ref": "refs/heads/staging", "after": "c" * 40}
    assert send(staging, "d-4").json()["deployed"] == ["web-staging"]


def test_backends_are_other_servers_never_this_one():
    from mas.deploy import validate_backends
    for bad in ("127.0.0.1:5432", "localhost:7070", "169.254.169.254:80", "[::1]:3000", "0.0.0.0:80"):
        with pytest.raises(DeployError, match="not another server"):
            validate_backends([bad])
    assert validate_backends(["10.0.0.12:3000", "[2001:db8::5]:3000"]) == ["10.0.0.12:3000", "[2001:db8::5]:3000"]


def test_another_acme_server_and_its_account_key_never_in_the_log(env):
    host, db, deployer, calls = env["host"], env["db"], env["deployer"], env["calls"]
    deployer.config.acme_server = "https://ca.internal.example/acme/acme/directory"
    deployer.config.acme_eab_kid, deployer.config.acme_eab_hmac_key = "kid-123", "s3cr3t-hmac_KEY"
    rid, ok = deploy_once(env, SHA1)
    log = deployer.log_path("web", rid).read_text(encoding="utf-8")
    assert ok, log
    certbot = next(a for a, _ in calls if "certonly" in a)
    assert certbot[certbot.index("--server") + 1] == "https://ca.internal.example/acme/acme/directory"
    assert certbot[certbot.index("--config") + 1] == "/etc/mas/acme.ini"
    assert "s3cr3t-hmac_KEY" not in log and "s3cr3t-hmac_KEY" not in " ".join(certbot)
    ini = host.real("/etc/mas/acme.ini")
    assert ini.read_text() == "eab-kid = kid-123\neab-hmac-key = s3cr3t-hmac_KEY\n" and ini.stat().st_mode & 0o777 == 0o600
    calls.clear()
    deployer.config.acme_server = "http://plain.example/directory"  # never without TLS
    rid, ok = deploy_once(env, SHA2)
    assert ok and not [a for a, _ in calls if "certonly" in a]
    assert "acme_server must be an https:// address" in deployer.log_path("web", rid).read_text(encoding="utf-8")


def test_releases_deployed_before_are_closed_once_at_startup(env):
    from mas.deploy import app_user
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host.write_text("/etc/group", "root:x:0:\nwww-data:x:33:\nmas-web:x:990:\n")
    rid, ok = deploy_once(env, SHA1)
    assert ok
    db.set_setting(deployer.CLOSED_KEY, None)  # as on a server updated from an earlier version
    host.executed.clear()
    assert deployer.close_existing_releases() == 1
    rel = host.real(f"/srv/mas/apps/web/releases/{SHA1}")
    assert ["chown", "-h", f"{app_user('web')}:{app_user('web')}", str(rel)] in host.executed
    host.executed.clear()
    assert deployer.close_existing_releases() == 0 and host.executed == []  # once only


def test_failed_builds_free_their_folder_and_keep_the_rollback_target(env):
    host, db, config = env["host"], env["db"], env["config"]
    first, _ = deploy_once(env, SHA1)
    second, _ = deploy_once(env, SHA2)  # live; SHA1 is the rollback target (keep_releases=2)
    env["health"]["ok"] = False
    failed = [deploy_once(env, sha)[0] for sha in (SHA3, SHA1)]
    releases = app_paths(config, "web").releases
    for rid in failed:
        assert db.get_release(rid)["status"] == "failed" and db.get_release(rid)["path"] is None
    assert "removed the folder of this failed build" in env["deployer"].log_path("web", failed[0]).read_text()
    assert host.exists(db.get_release(first)["path"])  # a failed rebuild of SHA1 did not take the kept SHA1 folder
    env["health"]["ok"] = True
    deploy_once(env, SHA3)
    # the failed builds never counted: the previous good release stays to roll back to
    assert sorted(host.listdir(releases)) == sorted([SHA2, SHA3])
    assert db.get_release(second)["path"]


def test_a_deploy_on_an_almost_full_disk_is_refused(env, monkeypatch):
    import shutil as shutil_mod
    from collections import namedtuple
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil_mod, "disk_usage", lambda p: usage(10 ** 10, 10 ** 10 - 300 * 1024 ** 2, 300 * 1024 ** 2))
    rid, ok = deploy_once(env, SHA1)
    assert not ok
    assert "only 300 MB free" in env["db"].get_release(rid)["error"]
    assert not any(c[0][:2] == ["git", "clone"] for c in env["calls"])  # nothing was written


def _watched_deploy(env):
    """SHA1 then SHA2 live; SHA2 is watched, SHA1 is where a rollback goes."""
    env["host"]._init = "systemd"
    restarts = {"n": 0, "state": "active"}
    env["host"]._commands = {"systemctl show *": {"output": ""}, **env["host"]._commands}
    real_run = env["host"].run

    def run(argv, *a, **k):
        if argv[:2] == ["systemctl", "show"]:
            from mas.host import CommandResult
            return CommandResult(0, f"NRestarts={restarts['n']}\nActiveState={restarts['state']}\n", "")
        return real_run(argv, *a, **k)

    env["host"].run = run
    env["deployer"]._start_worker = lambda: None  # the rollback runs when the test says so
    first, _ = deploy_once(env, SHA1)
    second, ok = deploy_once(env, SHA2)
    assert ok
    assert "watching it for 10 minutes" in env["deployer"].log_path("web", second).read_text()
    return first, second, restarts


def test_an_app_crashing_in_a_loop_after_going_live_is_rolled_back(env):
    db, deployer = env["db"], env["deployer"]
    first, second, restarts = _watched_deploy(env)
    told = []
    deployer.on_watch = lambda app, note: told.append(note)
    assert deployer.watch_tick() == []  # it holds
    restarts["n"] = 3
    assert deployer.watch_tick() == ["web"]
    rollback = db.list_releases("web", 1)[0]
    assert rollback["trigger"] == "rollback" and rollback["actor"] == "watchdog"
    assert deployer.run(rollback["id"])
    assert db.get_app("web")["current_release"] == rollback["id"]
    assert rollback["path"] == db.get_release(first)["path"]
    assert "restarted 3 times" in db.get_release(second)["error"] and told
    assert deployer.watch_tick() == []  # watched once only


def test_an_app_that_stops_answering_is_rolled_back_and_one_that_holds_is_not(env):
    db, deployer = env["db"], env["deployer"]
    _watched_deploy(env)
    env["health"]["ok"] = False
    assert deployer.watch_tick() == [] and deployer.watch_tick() == []
    assert deployer.watch_tick() == ["web"]  # three checks in a row

    env["health"]["ok"] = True
    db.set_setting("deploy:watch", None)
    _watched_deploy(env)
    import time
    assert deployer.watch_tick(now=time.time() + 601) == []  # ten minutes held: no longer watched
    assert deployer._watched() == {}


def test_an_app_asleep_on_purpose_is_not_rolled_back(env):
    """Stopped by the economy mode: the port refuses connections and systemd says "failed" (exit code 143)."""
    db, deployer = env["db"], env["deployer"]
    _, second, restarts = _watched_deploy(env)
    db.set_setting("asleep:web", "1")
    env["health"]["ok"] = False
    restarts["state"] = "failed"
    assert [deployer.watch_tick() for _ in range(5)] == [[]] * 5
    assert db.get_app("web")["current_release"] == second
    db.set_setting("asleep:web", None)  # awake again, and really broken this time
    assert deployer.watch_tick() == ["web"]


def test_a_rollback_wakes_the_app_up(env):
    db, deployer = env["db"], env["deployer"]
    first, _, _ = _watched_deploy(env)
    db.set_setting("asleep:web", "1")
    assert deployer.run(deployer.enqueue("web", "rollback", "me", rollback_to=first))
    assert db.get_setting("asleep:web") is None  # its units were started again


def test_a_newer_release_cancels_the_automatic_rollback(env):
    db, deployer = env["db"], env["deployer"]
    _, second, restarts = _watched_deploy(env)
    restarts["n"] = 5
    assert deployer.watch_tick() == ["web"]
    rollback = db.list_releases("web", 1)[0]["id"]
    third, ok = deploy_once(env, SHA3)  # someone pushed a fix meanwhile
    assert ok
    assert not deployer.run(rollback)
    assert db.get_app("web")["current_release"] == third
    assert "not needed anymore" in db.get_release(rollback)["error"]


def test_the_watch_can_be_turned_off(env):
    env["db"].set_setting("deploy:watch:off", "1")
    env["host"]._init = "systemd"
    deploy_once(env, SHA1)
    rid, ok = deploy_once(env, SHA2)
    assert ok and env["deployer"]._watched() == {}
    assert "watching" not in env["deployer"].log_path("web", rid).read_text()


def test_on_openrc_a_crash_loop_shows_as_a_new_process_on_the_port(env):
    """supervise-daemon restarts for ever and counts nothing: a new process on the port at every look is the sign."""
    db, deployer, host = env["db"], env["deployer"], env["host"]
    host._init = "openrc"
    pid = {"n": 100}
    real_run = host.run

    def run(argv, *a, **k):
        if argv[:2] == ["ss", "-tlnpH"]:
            from mas.host import CommandResult
            return CommandResult(0, f'LISTEN 0 511 127.0.0.1:7100 0.0.0.0:* users:(("node",pid={pid["n"]},fd=20))\n', "")
        return real_run(argv, *a, **k)

    host.run = run
    deployer._start_worker = lambda: None
    deploy_once(env, SHA1)
    rid, ok = deploy_once(env, SHA2)
    assert ok and deployer._watched()["web"]["pids"] == [100]
    assert deployer.watch_tick() == [] and deployer.watch_tick() == []  # the same process: it holds
    for n in (101, 102):
        pid["n"] = n
        assert deployer.watch_tick() == []
    pid["n"] = 103
    assert deployer.watch_tick() == ["web"]
    assert "started again 3 times" in db.get_release(rid)["error"]


def test_health_says_when_the_watch_is_off(env):
    from mas import health
    db = env["db"]
    assert health.check_deploy_watch(db) == []
    db.set_setting("deploy:watch:off", "1")
    [c] = health.check_deploy_watch(db)
    assert c.level == "info" and "deploy-watch on" in c.fix


def test_a_full_disk_after_the_switch_rolls_back_like_any_error(env, monkeypatch):
    host, db, config, deployer = env["host"], env["db"], env["config"], env["deployer"]
    first, _ = deploy_once(env, SHA1)

    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(deployer, "_install_unit", full)
    second, ok = deploy_once(env, SHA2)
    assert not ok and db.get_release(second)["status"] == "failed"
    assert host.readlink(app_paths(config, "web").current).endswith(SHA1)  # never left on the unchecked release
    assert db.get_release(first)["status"] == "live"


def test_a_build_log_on_a_full_disk_never_stops_the_failure_from_being_recorded(env, monkeypatch, tmp_path):
    from mas.deploy import ReleaseLog
    db, deployer = env["db"], env["deployer"]
    deploy_once(env, SHA1)
    real_init = ReleaseLog.__init__

    def on_full_disk(self, path, echo=None):
        real_init(self, Path("/dev/full"), echo)  # every write: ENOSPC
    monkeypatch.setattr(ReleaseLog, "__init__", on_full_disk)
    env["health"]["ok"] = False
    second, ok = deploy_once(env, SHA2)
    assert not ok and db.get_release(second)["status"] == "failed"  # not left "building"
    assert db.get_release(second)["path"] is None  # its folder is gone

    monkeypatch.undo()
    seen = []
    log = ReleaseLog(tmp_path / "x.log", seen.append)
    log.MAX_WRITE = 100
    for i in range(10):
        log.line(f"line {i} " + "x" * 20)
    log.close()
    assert len(seen) == 10 and "log cut at" in (tmp_path / "x.log").read_text()
    assert (tmp_path / "x.log").stat().st_size < 200


def test_a_build_whose_output_cannot_be_written_is_stopped(tmp_path):
    import sys
    import time

    from mas.host import Host

    host = Host(tmp_path)
    started = time.monotonic()

    def full(line):
        raise OSError(28, "No space left on device")
    with pytest.raises(OSError):
        host.stream([sys.executable, "-c", "import time\nprint('x', flush=True)\ntime.sleep(30)"], full)
    assert time.monotonic() - started < 10  # killed and waited for, not left running


def test_big_build_caches_are_emptied_by_the_apps_user(env):
    host, config, deployer = env["host"], env["config"], env["deployer"]
    deploy_once(env, SHA1)
    home = host.real(app_paths(config, "web").home)
    cache = home / ".npm" / "_cacache"
    cache.mkdir(parents=True)
    with open(cache / "big", "wb") as fh:
        fh.truncate(deployer.CACHE_MAX + 1)  # sparse
    (home / ".cache" / "pip").mkdir(parents=True)
    (home / ".cache" / "pip" / "small").write_text("x")
    host.executed.clear()
    deploy_once(env, SHA2)
    removals = [a for a in host.executed if a[:1] == ["runuser"] and "rm" in a]
    assert removals == [["runuser", "-u", "mas-web", "--", "rm", "-rf", "--", str(cache)]]


def test_webhook_refuses_an_address_after_many_bad_signatures(api):
    client, *_ = api
    raw, sig = signed({"zen": "hi"})
    forged = "sha256=" + "0" * 64
    from mas import webhook_guard
    for _ in range(webhook_guard.FAILS):
        r = client.post("/api/github/webhook", content=raw, headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": forged})
        assert r.status_code == 401
    # Even a valid delivery from that address waits now: its body is not read.
    r = client.post("/api/github/webhook", content=raw, headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": sig})
    assert r.status_code == 429 and r.headers["retry-after"]


def test_webhook_reads_few_bodies_at_once():
    import asyncio
    from mas.webhook_guard import MAX_READING, WebhookGuard
    from fastapi import HTTPException

    class Req:
        async def stream(self):
            yield b"x"

    guard = WebhookGuard()
    assert asyncio.run(guard.read(Req(), "1.2.3.4", "sig")) == b"x"
    assert guard.reading == 0  # released after the read
    guard.reading = MAX_READING
    for signature in ("sig", None):
        with pytest.raises(HTTPException) as e:
            asyncio.run(guard.read(Req(), "1.2.3.4", signature))
        assert e.value.status_code == (503 if signature else 401)


def test_a_domain_of_another_app_is_refused_at_once(api):
    from mas.api_deploy import taken_by
    from mas.deploy import DeployError
    client, db, _, h = api
    db.create_app("shop", name="shop", repo="acme/shop", branch="main", type="static", domain="shop.example.com",
                  aliases='["www.shop.example.com"]')
    db.create_app("blog", name="blog", repo="acme/blog", branch="main", type="static", domain="blog.example.com")
    for name in ("shop.example.com", "www.shop.example.com"):
        with pytest.raises(DeployError, match="app shop"):
            taken_by(db, "blog", [name])
    taken_by(db, "shop", ["shop.example.com"])  # its own names
    r = client.patch("/api/apps/blog", json={"domain": "shop.example.com"}, headers=h)
    assert r.status_code == 409 and "shop" in r.json()["detail"]
    assert db.get_app("blog")["domain"] == "blog.example.com"
    assert client.patch("/api/apps/blog", json={"domain": "news.example.com"}, headers=h).status_code == 200


def test_sysvinit_runs_apps_under_start_stop_daemon(env):
    """Devuan (sysvinit): an app instance is an LSB /etc/init.d script; its loop runs the app as the app's user."""
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host._init = "sysvinit"
    host.write_text("/sbin/start-stop-daemon", "")
    deployer.health_check = lambda url, h, t: (True, "HTTP 200")
    db.update_app("web", type="node", extra_ports=json.dumps([7101]), resources=json.dumps({"memory_mb": 512}))

    def scripts(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "package.json").write_text(json.dumps({"scripts": {"start": "node server.js"}}))

    host.stream_hooks.append(scripts)
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    script = host.read_text("/etc/init.d/mas-app-web")
    assert script.startswith("#!/bin/sh\n### BEGIN INIT INFO\n# Provides:          mas-app-web\n")
    assert "OWNER='mas-web:mas-web'" in script and "--chdir '/srv/mas/apps/web/current'" in script
    assert "\tPORT=7100\n" in script and "--max-old-space-size=384" in script
    assert "NAME=mas-app-web.2\n" in host.read_text("/etc/init.d/mas-app-web.2")
    assert host.real("/etc/init.d/mas-app-web").stat().st_mode & 0o777 == 0o755
    ran = [host._argv(a) for a in host.executed]
    assert ["service", "mas-app-web.2", "restart"] in ran
    assert any(a[:2] == ["sh", "-c"] and "update-rc.d" in a[2] and a[-1] == "mas-app-web" for a in ran)

    # scaled down: the second instance is stopped before its script goes away
    db.update_app("web", extra_ports="[]")
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()
    stops = [host._argv(a) for a in host.executed if host._argv(a)[-1:] == ["mas-app-web.2"]]
    assert any('service "$s" stop' in a[2] for a in stops if a[:2] == ["sh", "-c"])
    assert not host.exists("/etc/init.d/mas-app-web.2")


def test_runit_runs_apps_as_services_of_runsv(env):
    """Void (runit): an app instance is a folder of /etc/sv whose run script chpst runs as the app's user; scaling
    down stops the instance and removes its folder, whose run script is kept in /etc/mas/backups/sv."""
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host._init = "runit"
    for tool in ("sv", "chpst"):
        host.write_text(f"/usr/bin/{tool}", "")
    deployer.health_check = lambda url, h, t: (True, "HTTP 200")
    db.update_app("web", type="node", extra_ports=json.dumps([7101]), resources=json.dumps({"memory_mb": 512}))

    def scripts(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "package.json").write_text(json.dumps({"scripts": {"start": "node server.js"}}))

    host.stream_hooks.append(scripts)
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    run = host.read_text("/etc/sv/mas-app-web/run")
    assert run.startswith("#!/bin/sh\n") and "OWNER='mas-web:mas-web'" in run and "cd '/srv/mas/apps/web/current'" in run
    assert "\nPORT=7100\n" in run and "--max-old-space-size=384" in run and 'exec chpst -P -u "$OWNER"' in run
    assert "LOG='/var/log/mas/mas-app-web.log'" in run
    assert "\nPORT=7101\n" in host.read_text("/etc/sv/mas-app-web.2/run")
    assert host.real("/etc/sv/mas-app-web/run").stat().st_mode & 0o777 == 0o755
    control = host.read_text("/etc/sv/mas-app-web.2/control/t")
    assert 'kill -TERM "-$pid"' in control and host.real("/etc/sv/mas-app-web.2/control/t").stat().st_mode & 0o111
    assert host.exists("/etc/mas/apps/web.env.sh")
    ran = [host._argv(a) for a in host.executed]
    assert any(a[:2] == ["sh", "-c"] and "ln -s" in a[2] and a[-1] == "mas-app-web" for a in ran)
    assert any(a[:2] == ["sh", "-c"] and "sv restart" in a[2] and a[-1] == "mas-app-web.2" for a in ran)

    db.update_app("web", extra_ports="[]")
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()
    stops = [host._argv(a) for a in host.executed if host._argv(a)[-1:] == ["mas-app-web.2"]]
    assert any("sv stop" in a[2] and "rm -f" in a[2] for a in stops if a[:2] == ["sh", "-c"])
    assert not host.exists("/etc/sv/mas-app-web.2")
    assert host.glob("/etc/mas/backups/sv/mas-app-web.2.run.mas-bak-*")

    deployer.remove_app("web")
    assert not host.exists("/etc/sv/mas-app-web") and not host.exists("/etc/mas/apps/web.env.sh")


def test_dinit_runs_apps_as_dinit_services(env):
    """Artix with dinit: a service file in /etc/dinit.d runs the instance's script, kept in /etc/mas/dinit; scaling
    down stops the instance and removes both, its boot link included, and keeps copies out of /etc/dinit.d."""
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host._init = "dinit"
    host.write_text("/usr/bin/setpriv", "")
    deployer.health_check = lambda url, h, t: (True, "HTTP 200")
    db.update_app("web", type="node", extra_ports=json.dumps([7101]))

    def scripts(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "package.json").write_text(json.dumps({"scripts": {"start": "node server.js"}}))

    host.stream_hooks.append(scripts)
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    service = host.read_text("/etc/dinit.d/mas-app-web.2")
    assert "type = process\ncommand = /bin/sh /etc/mas/dinit/mas-app-web.2.run\nrestart = yes\n" in service
    run = host.read_text("/etc/mas/dinit/mas-app-web.2.run")
    assert "\nPORT=7101\n" in run and "PGFILE=/run/mas-mas-app-web.2.pgid" in run
    assert 'exec setpriv --reuid "${OWNER%%:*}" --regid "${OWNER#*:}" --init-groups --no-new-privs' in run
    assert host.real("/etc/mas/dinit/mas-app-web.2.run").stat().st_mode & 0o777 == 0o700
    ran = [host._argv(a) for a in host.executed]
    assert any(a[:2] == ["sh", "-c"] and "dinitctl --quiet enable" in a[2] and a[-1] == "mas-app-web" for a in ran)

    host.makedirs("/etc/dinit.d/boot.d")
    (Path(host.real("/etc/dinit.d/boot.d")) / "mas-app-web.2").symlink_to("../mas-app-web.2")
    db.update_app("web", extra_ports="[]")
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()
    for gone in ("/etc/dinit.d/mas-app-web.2", "/etc/mas/dinit/mas-app-web.2.run", "/etc/dinit.d/boot.d/mas-app-web.2"):
        assert not host.exists(gone) and not host.is_symlink(gone), gone
    assert host.glob("/etc/mas/backups/dinit.d/mas-app-web.2.mas-bak-*")
    assert not [p for p in host.glob("/etc/dinit.d/*") + host.glob("/etc/mas/dinit/*") if "mas-bak" in p]
    assert host.glob("/etc/mas/backups/dinit/mas-app-web.2.run.mas-bak-*")
    assert ["dinitctl", "--quiet", "unload", "mas-app-web.2"] in host.executed  # not left loaded, stopped

    deployer.remove_app("web")
    assert not host.exists("/etc/dinit.d/mas-app-web") and not host.exists("/etc/mas/dinit/mas-app-web.run")
    assert ["dinitctl", "--quiet", "unload", "mas-app-web"] in host.executed


def test_runit_without_chpst_refuses_an_app_process(env):
    host, db = env["host"], env["db"]
    host._init = "runit"
    host.write_text("/usr/bin/sv", "")
    rid, ok = deploy_once(env, SHA1)
    assert not ok and "runit" in db.get_release(rid)["error"]
    assert not host.exists("/etc/sv/mas-app-web")


def test_sysvinit_without_start_stop_daemon_refuses_an_app_process_before_switching(env):
    """sysvinit without start-stop-daemon (or runit): nothing would keep a Node app running, so the deploy stops
    with a clear reason, before the live release changes."""
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host._init = "sysvinit"
    rid, ok = deploy_once(env, SHA1)
    assert not ok
    error = db.get_release(rid)["error"]
    assert "sysvinit" in error and "start-stop-daemon" in error
    assert not host.exists("/srv/mas/apps/web/current")
    assert not host.exists("/etc/systemd/system/mas-app-web.service")


@pytest.mark.skipif(os.geteuid() != 0 or not shutil.which("start-stop-daemon"),
                    reason="runs the init script for real: root and start-stop-daemon")
def test_sysvinit_script_keeps_the_app_running_and_stops_all_of_it(tmp_path):
    """The generated script for real: the app starts in its own session, comes back after a crash, and stop ends the
    loop and the app; a pid file pointing at another process is not believed."""
    import subprocess
    import time as _time

    from mas.envcrypt import shell_env_file
    name = f"mas-app-test{os.getpid()}"
    env_file = tmp_path / "env.sh"
    env_file.write_text(shell_env_file({"OWNER": "evil", "PIDFILE": "/tmp/x", "GREETING": "it's $(id)"}))
    pids = tmp_path / "pids"
    (tmp_path / "app.sh").write_text(f'echo "$GREETING|$PORT|$OWNER" > {tmp_path}/env.out; echo $$ >> {pids}; '
                                     'exec sleep 300\n')
    app = f"/bin/sh {tmp_path}/app.sh"
    script = tmp_path / name
    script.write_text(templates.sysv_unit(name, "test", "acme/test", "root", str(tmp_path), str(env_file), 7199,
                                          "/usr/bin:/bin", app, str(tmp_path / "app.log")))
    script.chmod(0o755)

    def sh(verb):
        return subprocess.run([str(script), verb], capture_output=True, text=True, timeout=30)

    def wait(cond):
        for _ in range(100):
            if cond():
                return True
            _time.sleep(0.1)
        return False

    try:
        assert sh("status").returncode == 3
        started = sh("start")
        assert started.returncode == 0, started.stderr
        assert wait(lambda: pids.exists() and pids.read_text().strip())
        assert sh("status").returncode == 0
        assert (tmp_path / "env.out").read_text() == "it's $(id)|7199|evil\n"  # the app's own, nothing expanded
        first = int(pids.read_text().split()[0])
        os.kill(first, 9)  # the app crashes: the loop starts it again
        assert wait(lambda: len(pids.read_text().split()) == 2)
        second = int(pids.read_text().split()[1])
        assert sh("stop").returncode == 0
        assert wait(lambda: not os.path.exists(f"/proc/{second}"))
        assert sh("status").returncode == 3 and not os.path.exists(f"/run/{name}.pid")
        # a pid file naming some other process (a pid reused): neither believed nor signalled
        other = subprocess.Popen(["sleep", "30"], start_new_session=True)
        Path(f"/run/{name}.pid").write_text(f"{other.pid}\n")
        assert sh("status").returncode == 3
        sh("stop")
        assert other.poll() is None
        other.kill()
    finally:
        sh("stop")
        Path(f"/run/{name}.pid").unlink(missing_ok=True)


def test_init_script_backups_stay_out_of_init_d_and_are_never_instances(env):
    """A copy of an app's /etc/init.d script next to it would be one more service carrying the same name: on
    sysvinit, stopping that copy as a scaled-down instance stopped the app itself. Copies go to /etc/mas/backups."""
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host._init = "sysvinit"
    host.write_text("/sbin/start-stop-daemon", "")
    deployer.health_check = lambda url, h, t: (True, "HTTP 200")
    db.update_app("web", type="node", extra_ports=json.dumps([7101]))

    def scripts(argv, cwd, env_vars):
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "package.json").write_text(json.dumps({"scripts": {"start": "node server.js"}}))

    host.stream_hooks.append(scripts)
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    db.update_app("web", resources=json.dumps({"memory_mb": 256}))  # the scripts change: their copies are kept
    rid, ok = deploy_once(env, SHA2)
    assert ok, deployer.log_path("web", rid).read_text()
    init_d = sorted(p.name for p in host.real("/etc/init.d").iterdir() if p.name.startswith("mas-app-web"))
    assert init_d == ["mas-app-web", "mas-app-web.2"]
    copies = list(host.real("/etc/mas/backups/init.d").iterdir())
    assert copies and all(c.stat().st_mode & 0o777 == 0o600 for c in copies)
    # a stray file named like an instance copy (left by an older Mas) is never taken for an instance
    host.write_text("/etc/init.d/mas-app-web.mas-bak-20250101000000", "#!/bin/sh\nNAME=mas-app-web\n", mode=0o755)
    host.executed.clear()
    db.update_app("web", extra_ports="[]")
    rid, ok = deploy_once(env, SHA1)
    assert ok, deployer.log_path("web", rid).read_text()
    ran = [" ".join(host._argv(a)) for a in host.executed]
    assert not any("mas-bak" in a for a in ran)
    assert any(a.endswith("mas-app-web.2") and "stop" in a for a in ran)
    assert "update-rc.d mas-app-web.2 remove" in ran  # its boot links go with it
    assert host.exists("/etc/init.d/mas-app-web") and not host.exists("/etc/init.d/mas-app-web.2")
    # moved out of /etc/init.d at that deploy, kept in the backups
    assert not host.exists("/etc/init.d/mas-app-web.mas-bak-20250101000000")
    assert host.read_text("/etc/mas/backups/init.d/mas-app-web.mas-bak-20250101000000").startswith("#!/bin/sh")
