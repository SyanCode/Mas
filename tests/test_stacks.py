"""Ready-made services: catalog, checks, compose files, deploy, mail setup, removal."""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

import pytest
import server
import yaml
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.deploy import ReleaseLog
from mas.host import FixtureHost
from mas.stacks import TEMPLATES, Ctx, StackError, check_options, dkim_record

PASSWORD = "correct horse battery"
RUNNING = '[{"Service": "minecraft", "State": "running", "Health": ""}]'


def ctx(template: str, options: dict, **kw) -> Ctx:
    return Ctx(kw.get("id", "x"), check_options(TEMPLATES[template], options), kw.get("secrets", {}),
               "/srv/mas/stacks/x/data", "/srv/mas/stacks/x/data", kw.get("web_port"), kw.get("ports", {}),
               kw.get("domain"), cert=kw.get("cert"))


def test_options_are_checked():
    mc = TEMPLATES["minecraft"]
    with pytest.raises(StackError, match="EULA"):
        check_options(mc, {})
    opts = check_options(mc, {"eula": True, "max_players": 20, "unknown": "x"})
    assert opts["server_type"] == "PAPER" and opts["max_players"] == 20 and "unknown" not in opts
    for bad in ({"eula": True, "max_players": 0}, {"eula": True, "mode": "god"}, {"eula": True, "motd": "a\nb"},
                {"eula": True, "max_players": "10"}):
        with pytest.raises(StackError):
            check_options(mc, bad)
    mail = TEMPLATES["mail"]
    assert check_options(mail, {"mail_domain": "Example.COM", "mailbox": "Contact"})["mail_domain"] == "example.com"
    for bad in ({"mail_domain": "nope"}, {"mail_domain": "example.com", "mailbox": "a b"}):
        with pytest.raises(StackError):
            check_options(mail, bad)
    custom = TEMPLATES["custom"]
    assert check_options(custom, {"image": "ghcr.io/owner/app:1.2", "public_ports": "25565:25565, 19132:19132/udp",
                                  "env": "A=1\n# note\nB=two words"})["image"] == "ghcr.io/owner/app:1.2"
    for bad in ({"image": "Bad Image"}, {"image": "nginx", "public_ports": "80"}, {"image": "nginx", "env": "1A=x"},
                {"image": "nginx", "volume": "data"}, {"image": "nginx;rm -rf /"}):
        with pytest.raises(StackError):
            check_options(custom, bad)


def test_compose_files():
    mc = TEMPLATES["minecraft"].compose(ctx("minecraft", {"eula": True, "whitelist": "Alice,Bob"},
                                            ports={"game": 25570}))["services"]["minecraft"]
    assert mc["ports"] == ["25570:25565/tcp"] and mc["environment"]["EULA"] == "TRUE"
    assert mc["environment"]["WHITELIST"] == "Alice,Bob" and mc["volumes"] == ["/srv/mas/stacks/x/data:/data"]
    kuma = TEMPLATES["uptime-kuma"].compose(ctx("uptime-kuma", {}, web_port=7105, domain="up.example.com"))
    assert kuma["services"]["uptime-kuma"]["ports"] == ["127.0.0.1:7105:3001"]  # nginx only
    assert kuma["services"]["uptime-kuma"]["logging"]["options"]["max-size"] == "10m"  # Docker logs rotated
    mail = TEMPLATES["mail"].compose(ctx("mail", {"mail_domain": "example.com"}, domain="mail.example.com",
                                         ports={"smtp": 25, "submissions": 465, "submission": 587, "imaps": 993},
                                         cert="mail.example.com"))
    svc = mail["services"]["mailserver"]
    assert svc["hostname"] == "mail.example.com" and "25:25" in svc["ports"]
    # its own certificate only: never the key of every site of the server
    assert not any(v.startswith("/etc/letsencrypt:") for v in svc["volumes"])
    assert "/etc/letsencrypt/live/mail.example.com:/etc/letsencrypt/live/mail.example.com:ro" in svc["volumes"]
    assert "/etc/letsencrypt/archive/mail.example.com:/etc/letsencrypt/archive/mail.example.com:ro" in svc["volumes"]
    assert svc["environment"]["SSL_TYPE"] == "letsencrypt"
    # behind a wildcard certificate: its folder, seen at the name the mail server looks for
    wild = TEMPLATES["mail"].compose(ctx("mail", {"mail_domain": "example.com"}, domain="mail.example.com",
                                         ports={"smtp": 25, "submissions": 465, "submission": 587, "imaps": 993},
                                         cert="mas-wildcard-example.com"))["services"]["mailserver"]["volumes"]
    assert "/etc/letsencrypt/live/mas-wildcard-example.com:/etc/letsencrypt/live/mail.example.com:ro" in wild
    assert "/etc/letsencrypt/archive/mas-wildcard-example.com:/etc/letsencrypt/archive/mas-wildcard-example.com:ro" in wild
    # no certificate yet: nothing mounted (Docker would make an empty folder where certbot must create it)
    none = TEMPLATES["mail"].compose(ctx("mail", {"mail_domain": "example.com"}, domain="mail.example.com",
                                         ports={"smtp": 25, "submissions": 465, "submission": 587, "imaps": 993}))
    assert not any("letsencrypt" in v for v in none["services"]["mailserver"]["volumes"])
    custom = TEMPLATES["custom"].compose(ctx("custom", {"image": "nginx:alpine", "web_port": 80,
                                                        "public_ports": "2222:22"}, web_port=7106))
    assert custom["services"]["app"]["ports"] == ["127.0.0.1:7106:80", "2222:22"]
    assert "environment" not in custom["services"]["app"]


def test_catalog_texts_are_listed_for_translation():
    from pathlib import Path

    from mas.stacks import ui_texts
    listed = (Path(__file__).resolve().parent.parent / "web" / "lib" / "stackTexts.ts").read_text(encoding="utf-8")
    missing = [t for t in ui_texts() if f"msg({json.dumps(t, ensure_ascii=False)})" not in listed]
    assert not missing, f"run `python -m mas.stacks > web/lib/stackTexts.ts`: {missing[:5]}"


def test_data_lives_in_the_data_folder():
    """What every template keeps is in /srv/mas/stacks/<name>/data (backups and the docs rely on it)."""
    from mas.stacks import TEMPLATES
    for t in TEMPLATES.values():
        options = {f["key"]: f.get("default") for f in t.fields}
        options.update({"eula": True, "mail_domain": "e2e.test", "image": "nginx", "volume": "/data"})
        c = Ctx("x", options, {"admin_token": "t", "mailbox_password": "p", "root_password": "r"}, "/srv/mas/stacks/x/data",
                "/srv/mas/stacks/x/data", 7100, {p.name: p.container for p in t.ports}, "x.example.com")
        for service in t.compose(c)["services"].values():
            for volume in service.get("volumes", []):
                source = volume.split(":")[0]
                if source.startswith("/srv/mas/stacks/"):
                    assert source == c.data or source.rsplit("/", 1)[0] == c.data, (t.id, volume)
                    assert not source.startswith(f"{c.data}/data"), (t.id, volume)


def test_dkim_record():
    text = ('mail._domainkey\tIN\tTXT\t( "v=DKIM1; h=sha256; k=rsa; "\n\t  "p=MIIBIjANBg"\n\t  "kqhkiG9w0" )'
            '  ; ----- DKIM key mail for example.com\n')
    assert dkim_record(text) == "v=DKIM1; h=sha256; k=rsa; p=MIIBIjANBgkqhkiG9w0"


@pytest.fixture
def env(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(host, Config(cookie_secure=False), db, background=False)
    deployer = app.state.deployer
    deployer.enqueue = lambda app_id, trigger, actor, sha=None, rollback_to=None: db.create_release(
        app_id, trigger, actor, sha)
    client = TestClient(app)
    csrf = client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]
    return client, host, db, deployer, {"X-CSRF-Token": csrf}


def test_minecraft_server(env):
    client, host, db, deployer, h = env
    names = [t["id"] for t in client.get("/api/stacks/templates").json()]
    assert {"minecraft", "mail", "uptime-kuma", "custom"} <= set(names)
    body = {"template": "minecraft", "id": "mc", "options": {"eula": True, "memory": "4G"}, "ports": {"game": 25565}}
    assert client.post("/api/stacks", json={**body, "options": {}}, headers=h).status_code == 400  # no EULA
    assert client.post("/api/stacks", json={**body, "ports": {"game": 22}}, headers=h).status_code == 400
    r = client.post("/api/stacks", json=body, headers=h)
    assert r.status_code == 200, r.text
    app = db.get_app("mc")
    assert app["mode"] == "stack" and app["port"] is None and app["repo"] == ""
    taken = client.post("/api/stacks", json={**body, "id": "mc2"}, headers=h)
    assert taken.status_code == 400 and "25565" in taken.json()["detail"]  # same port twice

    host._commands["docker compose -p mas-mc * pull"] = {"output": "Pulled"}
    host._commands["docker compose -p mas-mc * up -d --remove-orphans"] = {"output": "Started"}
    host._commands["docker compose -p mas-mc * ps --all --format json"] = {"output": RUNNING}
    rid = r.json()["release_id"]
    assert deployer.run(rid), deployer.log_path("mc", rid).read_text()
    compose = yaml.safe_load(host.read_text("/srv/mas/stacks/mc/docker-compose.yml"))
    env = compose["services"]["minecraft"]["environment"]
    assert env["MAX_MEMORY"] == "4G" and env["INIT_MEMORY"] == "512M" and "MEMORY" not in env  # grows when needed
    assert db.get_app("mc")["current_release"] == rid
    info = client.get("/api/apps/mc/stack").json()
    assert info["template"]["id"] == "minecraft" and info["rows"][0]["label"] == "Server address"
    assert client.get("/api/apps/mc").json()["stack"]["template"] == "minecraft"

    # settings: new options, the others kept, then a redeploy
    r = client.put("/api/apps/mc/stack", json={"options": {"difficulty": "hard"}}, headers=h)
    assert r.status_code == 200
    options = json.loads(db.get_app("mc")["stack"])["options"]
    assert options["difficulty"] == "hard" and options["memory"] == "4G"

    # a container that dies right away fails the deploy, with its logs
    host._commands["docker compose -p mas-mc * ps --all --format json"] = {
        "output": '{"Service": "minecraft", "State": "exited"}\n'}
    host._commands["docker compose -p mas-mc * logs *"] = {"output": "Failed to bind to port"}
    assert not deployer.run(r.json()["release_id"])
    assert "Failed to bind" in db.get_release(r.json()["release_id"])["error"]

    # controls and removal
    host._commands["docker compose -p mas-mc * restart"] = {"output": ""}
    assert client.post("/api/apps/mc/stack/restart", headers=h).status_code == 200
    assert client.post("/api/apps/mc/stack/reboot", headers=h).status_code == 400
    host._commands["docker compose -p mas-mc * down --remove-orphans"] = {"output": "Removed"}
    r = client.delete("/api/apps/mc", params={"purge": True}, headers=h)
    assert r.status_code == 200 and db.get_app("mc") is None
    assert not host.exists("/srv/mas/stacks/mc")


def test_mail_server_setup(env, tmp_path):
    client, host, db, deployer, h = env
    body = {"template": "mail", "id": "mail", "domain": "mail.example.com",
            "options": {"mail_domain": "example.com", "mailbox": "contact"}}
    assert client.post("/api/stacks", json={**body, "domain": None}, headers=h).status_code == 400
    assert client.post("/api/stacks", json=body, headers=h).status_code == 200
    stacks = client.app.state.stacks
    app = db.get_app("mail")
    ctx = stacks.ctx(app)
    assert ctx.ports == {"smtp": 25, "submissions": 465, "submission": 587, "imaps": 993}
    assert len(ctx.secrets["mailbox_password"]) >= 16

    calls: list[list[str]] = []
    stacks.exec = lambda a, service, args, retries=1, label=None: calls.append(args) or ""
    stacks.compose = lambda a, args, rlog=None, timeout=900: calls.append(["compose", *args]) or ""
    stacks._wait = lambda a, rlog, timeout=180, healthy=False: calls.append(["wait", healthy])
    TEMPLATES["mail"].after(stacks, app, ctx, ReleaseLog(tmp_path / "m.log"))
    assert calls[0] == ["setup", "email", "add", "contact@example.com", ctx.secrets["mailbox_password"]]
    assert calls[1] == ["setup", "config", "dkim", "domain", "example.com"] and calls[2] == ["compose", "restart"]
    assert calls[3] == ["wait", True]  # the deploy ends once the server is healthy (IMAP listening)
    assert calls[4] == ["doveadm", "auth", "test", "contact@example.com", ctx.secrets["mailbox_password"]]

    host.makedirs("/srv/mas/stacks/mail/data/config/opendkim/keys/example.com")
    host.write_text("/srv/mas/stacks/mail/data/config/opendkim/keys/example.com/mail.txt",
                    'mail._domainkey IN TXT ( "v=DKIM1; k=rsa; " "p=ABC" )')
    host.write_text("/srv/mas/stacks/mail/data/config/postfix-accounts.cf", "contact@example.com|{SHA512-CRYPT}x")
    calls.clear()
    TEMPLATES["mail"].after(stacks, app, ctx, ReleaseLog(tmp_path / "m2.log"))
    assert [c[0] for c in calls] == ["wait", "doveadm"]  # already set up: only waits for it
    info = client.get("/api/apps/mail/stack").json()
    records = {(r["type"], r["name"]): r["value"] for r in info["dns"]}
    assert records[("MX", "example.com")] == "10 mail.example.com"
    assert records[("TXT", "mail._domainkey.example.com")] == "v=DKIM1; k=rsa; p=ABC"
    assert any(r.get("secret") for r in info["rows"] if r["label"] == "Password")

    # The container owns that folder: a link it plants (to an app's variables) must not be read by root and shown.
    import os
    keys = "/srv/mas/stacks/mail/data/config/opendkim/keys"
    host.write_text("/etc/mas/apps/shop.env", 'DATABASE_URL="postgres://u:S3cret@db/x"\n')
    os.unlink(host.real(f"{keys}/example.com/mail.txt"))
    os.symlink(host.real("/etc/mas/apps/shop.env"), host.real(f"{keys}/example.com/mail.txt"))
    leaked = [r for r in client.get("/api/apps/mail/stack").json()["dns"] if "S3cret" in str(r.get("value"))]
    assert leaked == []
    os.unlink(host.real(f"{keys}/example.com/mail.txt"))
    os.rmdir(host.real(f"{keys}/example.com"))
    os.makedirs(host.real("/etc/mas/apps/fake"), exist_ok=True)
    host.write_text("/etc/mas/apps/fake/mail.txt", '"S3cret"')
    os.symlink(host.real("/etc/mas/apps/fake"), host.real(f"{keys}/example.com"))  # the folder itself a link
    assert "S3cret" not in str(client.get("/api/apps/mail/stack").json()["dns"])

    r = client.post("/api/apps/mail/stack/actions/add-mailbox", json={"values": {"name": "Sales"}}, headers=h)
    assert r.status_code == 200 and r.json()["output"].startswith("sales@example.com created")
    assert calls[-2][:4] == ["setup", "email", "add", "sales@example.com"]
    assert calls[-1][:4] == ["doveadm", "auth", "test", "sales@example.com"]  # usable when shown
    bad = client.post("/api/apps/mail/stack/actions/add-mailbox", json={"values": {"name": "a b"}}, headers=h)
    assert bad.status_code == 400
    assert client.post("/api/apps/mail/stack/actions/nope", json={}, headers=h).status_code == 400


def test_minecraft_mods_and_plugins():
    mc = TEMPLATES["minecraft"]
    paper = mc.compose(ctx("minecraft", {
        "eula": True, "modrinth": "luckperms, essentialsx\nlithium", "spiget": "28140",
        "urls": "https://example.com/a.jar\nhttps://example.com/b.jar", "env": "ALLOW_FLIGHT=TRUE",
        "seed": "42"}, secrets={"rcon": "pw"}, ports={"game": 25565}))["services"]["minecraft"]["environment"]
    assert paper["MODRINTH_PROJECTS"] == "luckperms,essentialsx,lithium" and paper["SPIGET_RESOURCES"] == "28140"
    assert paper["PLUGINS"] == "https://example.com/a.jar,https://example.com/b.jar" and "MODS" not in paper
    assert paper["ALLOW_FLIGHT"] == "TRUE" and paper["SEED"] == "42" and paper["RCON_PASSWORD"] == "pw"
    fabric = mc.compose(ctx("minecraft", {"eula": True, "server_type": "FABRIC", "urls": "https://x.io/m.jar"},
                            ports={"game": 25565}))["services"]["minecraft"]["environment"]
    assert fabric["MODS"] == "https://x.io/m.jar" and "PLUGINS" not in fabric
    pack = mc.compose(ctx("minecraft", {"eula": True, "modpack": "fabulously-optimized"},
                          ports={"game": 25565}))["services"]["minecraft"]["environment"]
    assert pack["TYPE"] == "MODRINTH" and pack["MODRINTH_MODPACK"] == "fabulously-optimized"
    for bad in ({"urls": "http://insecure/a.jar"}, {"spiget": "abc"}, {"modrinth": "bad name!"},
                {"modpack": "a b"}, {"env": "no equals"}):
        with pytest.raises(StackError):
            check_options(mc, {"eula": True, **bad})


def test_minecraft_file_actions():
    from mas.stacks import _mc_add_file, _mc_files, _mc_remove_file

    host = FixtureHost("tests/fixtures/server")
    c = ctx("minecraft", {"eula": True}, secrets={"rcon": "x"}, ports={"game": 25565})
    c.files = "/srv/mas/stacks/x/data"
    host.makedirs("/srv/mas/stacks/x/data/plugins")
    host.write_bytes("/srv/mas/stacks/x/data/plugins/a.jar", b"x")

    class Mgr:
        pass
    mgr = Mgr()
    mgr.host = host
    mgr.template_of = lambda app: (None, {})
    assert "a.jar" in _mc_files(mgr, {}, c, {})
    for bad in ("../x.jar", "a.txt", "nope.jar"):
        with pytest.raises(StackError):
            _mc_remove_file(mgr, {}, c, {"name": bad})
    assert "removed" in _mc_remove_file(mgr, {}, c, {"name": "a.jar"})
    with pytest.raises(StackError):
        _mc_add_file(mgr, {}, c, {"url": "http://x.io/a.jar"})
    with pytest.raises(StackError):
        _mc_add_file(mgr, {}, c, {"url": "https://x.io/a.jar", "name": "../evil.jar"})


def test_addon_search_and_selection(env, monkeypatch):
    from mas import addons

    client, host, db, deployer, h = env
    options = {"eula": True, "version": "1.21.4", "modrinth": "luckperms", "spiget": "28140"}
    body = {"template": "minecraft", "id": "mc", "options": options, "ports": {"game": 25565}}
    assert client.post("/api/stacks", json=body, headers=h).status_code == 200
    calls = []

    def fake(url, timeout=10):
        calls.append(url)
        if "/search?" in url:
            return {"hits": [{"slug": "lithium", "title": "Lithium", "description": "d", "downloads": 5}]}
        if "/projects?" in url:
            return [{"slug": "luckperms", "id": "abc", "title": "LuckPerms", "icon_url": None}]
        return {"name": "Some plugin", "tag": "tag"}
    monkeypatch.setattr(addons, "_get", fake)
    r = client.get("/api/apps/mc/stack/addons/search?q=lith").json()
    assert r["hits"][0]["id"] == "lithium" and r["version"] == "1.21.4"
    assert "project_type%3Aplugin" in calls[0]  # plugins (EssentialsX…) are not "mod" projects on Modrinth
    assert "categories%3Apaper" in calls[0] and "versions%3A1.21.4" in calls[0]
    sel = client.get("/api/apps/mc/stack/addons").json()
    assert sel["searchable"] and [a["name"] for a in sel["selected"]] == ["LuckPerms", "Some plugin"]
    assert client.get("/api/apps/mc/stack/addons/search?source=nope").status_code == 400
    # applying = the usual settings update, which redeploys (reloads) the server
    r = client.put("/api/apps/mc/stack", json={"options": {"modrinth": "luckperms, lithium", "spiget": ""}}, headers=h)
    assert r.status_code == 200
    assert json.loads(db.get_app("mc")["stack"])["options"]["modrinth"] == "luckperms, lithium"


def test_a_read_only_account_or_token_never_reads_a_stack_secret(env):
    client, host, db, deployer, h = env
    r = client.post("/api/stacks", json={"template": "vaultwarden", "id": "vw", "domain": "vault.example.com"}, headers=h)
    assert r.status_code == 200, r.text
    rows = client.get("/api/apps/vw/stack").json()["rows"]
    token = next(x for x in rows if x["label"] == "Admin token")
    assert token["value"] and token["secret"]  # the administrator sees it, to log in to /admin

    db.create_user("eve", auth.hash_password(PASSWORD), role="viewer")
    eve = TestClient(client.app)
    assert eve.post("/api/login", json={"username": "eve", "password": PASSWORD}).status_code == 200
    seen = {x["label"]: x for x in eve.get("/api/apps/vw/stack").json()["rows"]}
    assert seen["Admin token"]["value"] == "" and seen["Admin token"]["hidden"]
    assert seen["Admin page"]["value"].startswith("https://vault.example.com")  # the rest stays visible

    uid = db.get_user("admin")["id"]
    plain = "mas_pat_" + "a" * 40
    db.create_api_token("ro", auth.hash_token(plain), uid, "read", None)
    via_token = TestClient(client.app).get("/api/apps/vw/stack", headers={"Authorization": f"Bearer {plain}"})
    assert via_token.status_code == 200
    assert next(x for x in via_token.json()["rows"] if x["label"] == "Admin token")["value"] == ""


def test_sxnmail(env):
    client, host, db, deployer, h = env
    sx = TEMPLATES["sxnmail"]
    assert check_options(sx, {"admin": "Syan@SXNweb.fr"})["admin"] == "syan@sxnweb.fr"
    for bad in ({"admin": "nope"}, {"admin": "a b@example.com"}, {"admin": "a@example.com", "version": "x;rm"}, {"admin": "a@example.com", "version": "-x"}):
        with pytest.raises(StackError):
            check_options(sx, bad)

    compose = sx.compose(ctx("sxnmail", {"admin": "syan@example.com"}, domain="mail.example.com", web_port=7110,
                             secrets={"admin_password": "pw", "session_secret": "ss"},
                             ports={"smtp": 25, "submissions": 465, "submission": 587, "imaps": 993, "sieve": 4190}))
    mail, web = compose["services"]["mail"], compose["services"]["web"]
    assert mail["image"] == "mas-x-server:local" and mail["build"] == {"context": "/srv/mas/stacks/x/src/server"}
    assert web["build"] == {"context": "/srv/mas/stacks/x/src"} and "25:25" in mail["ports"]
    assert mail["environment"]["TLS_CERT"] == "/etc/letsencrypt/live/mail.example.com/fullchain.pem"
    assert not any(v.startswith("/etc/letsencrypt:") for v in mail["volumes"])
    assert mail["cap_add"] == ["NET_ADMIN"] and "cap_add" not in web  # fail2ban, in the mail container only
    assert web["ports"] == ["127.0.0.1:7110:3000"]  # the webmail only behind nginx
    assert web["environment"]["IMAP_HOST"] == "mail" and web["environment"]["SESSION_SECRET"] == "ss"
    assert web["volumes"] == mail["volumes"][:1] == ["/srv/mas/stacks/x/data:/data"]  # one shared database

    # staging next to a running server: every port can be moved, SMTP included
    body = {"template": "sxnmail", "id": "sxnmail", "domain": "mail.example.com", "options": {"admin": "syan@example.com"},
            "ports": {"smtp": 2525, "submissions": 4465, "submission": 5587, "imaps": 9993, "sieve": 4191}}
    r = client.post("/api/stacks", json=body, headers=h)
    assert r.status_code == 200, r.text
    app = db.get_app("sxnmail")
    stacks = client.app.state.stacks
    c = stacks.ctx(app)
    assert c.ports["smtp"] == 2525 and len(c.secrets["admin_password"]) >= 16
    assert len(c.secrets["session_secret"]) >= 64  # the webmail's encrypted session needs 32 characters at least

    # a service created with a short session key gets a long one on its next deploy, the rest kept
    from mas.envcrypt import decrypt_env, encrypt_env, load_fernet
    fernet = load_fernet(host, client.app.state.stacks.config.secret_key_path)
    old = decrypt_env(fernet, app["env"])
    db.update_app("sxnmail", env=encrypt_env(fernet, {**old, "session_secret": "x" * 24}))
    fixed = stacks._missing_secrets(db.get_app("sxnmail"), TEMPLATES["sxnmail"])
    now = decrypt_env(fernet, fixed["env"])
    assert len(now["session_secret"]) >= 64 and now["admin_password"] == old["admin_password"]
    assert stacks._missing_secrets(fixed, TEMPLATES["sxnmail"]) is fixed  # long enough: untouched
    info = client.get("/api/apps/sxnmail/stack").json()
    assert any(row.get("secret") for row in info["rows"] if row["label"] == "Password")

    # read-only inspection of a poste.io server
    host._commands["docker ps --filter ancestor=analogic/poste.io --format {{.Names}}"] = {"output": "poste\n"}
    host._commands["docker inspect --format {{json .Config.Image}} {{json .Mounts}} poste"] = {
        "output": '"analogic/poste.io:2.4" ' + json.dumps([{"Source": "/var/lib/poste", "Destination": "/data"}])}
    host._commands["docker inspect --format {{json .Config.Image}} {{json .Mounts}} db"] = {
        "output": '"postgres:16" ' + json.dumps([{"Source": "/var/lib/pg", "Destination": "/data"}])}
    other = client.post("/api/apps/sxnmail/stack/actions/inspect-poste", json={"values": {"container": "db"}}, headers=h)
    assert other.status_code == 400 and "not a poste.io" in other.text
    host._commands["docker run --rm --network none -v /var/lib/poste:/migrate:ro --entrypoint *"] = {"output": "== Bases SQLite ==\nusers"}
    r = client.post("/api/apps/sxnmail/stack/actions/inspect-poste", json={"values": {}}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["output"].startswith("poste.io data: /var/lib/poste") and "Bases SQLite" in r.json()["output"]
    bad = client.post("/api/apps/sxnmail/stack/actions/inspect-poste", json={"values": {"container": "a;b"}}, headers=h)
    assert bad.status_code == 400

    # import: poste.io read-only, the stack's data folder written; --replace only when asked
    host._commands["docker run --rm --network none -v /var/lib/poste:/migrate:ro -v *"] = {"output": "== Mails ==\nImport terminé."}
    r = client.post("/api/apps/sxnmail/stack/actions/import-poste", json={"values": {}}, headers=h)
    assert r.status_code == 200, r.text
    assert "Import terminé" in r.json()["output"]
    run = [c for c in host.executed if c[:2] == ["docker", "run"] and "apply" in c][-1]
    assert "/var/lib/poste:/migrate:ro" in run and f"{c.data}:/data" in run and run[-1] == "apply"
    r = client.post("/api/apps/sxnmail/stack/actions/import-poste", json={"values": {"replace": True}}, headers=h)
    assert r.status_code == 200
    run = [c for c in host.executed if c[:2] == ["docker", "run"] and "apply" in c][-1]
    assert run[-2:] == ["apply", "--replace"]
    r = client.post("/api/apps/sxnmail/stack/actions/import-poste", json={"values": {"replace": "yes"}}, headers=h)
    run = [c for c in host.executed if c[:2] == ["docker", "run"] and "apply" in c][-1]
    assert run[-1] == "apply"  # only a real true asks for --replace


def test_sxnmail_builds_from_its_repository(env, tmp_path):
    client, host, db, deployer, h = env
    body = {"template": "sxnmail", "id": "sxm", "domain": "mail.example.com", "options": {"admin": "syan@example.com"},
            "ports": {"smtp": 2526, "submissions": 4466, "submission": 5588, "imaps": 9994, "sieve": 4192}}
    assert client.post("/api/stacks", json=body, headers=h).status_code == 200
    stacks = client.app.state.stacks
    app = db.get_app("sxm")
    template, _ = stacks.template_of(app)
    assert template.source == "SyanCode/SXNMail"

    class FakeGitHub:
        def installation_for(self, repo):
            assert repo == "SyanCode/SXNMail"
            return 7

        def token(self, installation):
            return "ghs_secret"

    stacks.deployer.github = lambda: FakeGitHub()
    host._commands["git clone --depth 1 --branch main https://github.com/SyanCode/SXNMail.git *"] = {"output": ""}
    host._commands["git -C * rev-parse --short HEAD"] = {"output": "abc1234\n"}
    log = ReleaseLog(tmp_path / "s.log")
    stacks._fetch_source(template, stacks.ctx(app), log)
    text = (tmp_path / "s.log").read_text()
    assert "SyanCode/SXNMail at abc1234" in text and "ghs_secret" not in text  # the token never reaches the log

    # a commit id is not a branch: fetched by its id
    db.update_app("sxm", stack=json.dumps({**json.loads(app["stack"]),
                                           "options": {**json.loads(app["stack"])["options"], "version": "f92f90e"}}))
    host._commands["git clone --depth 1 --branch f92f90e *"] = {"returncode": 128}
    host._commands["git init -q *"] = {"output": ""}
    host._commands["git -C * fetch --depth 1 https://github.com/SyanCode/SXNMail.git f92f90e"] = {"output": ""}
    host._commands["git -C * checkout -q FETCH_HEAD"] = {"output": ""}
    stacks._fetch_source(template, stacks.ctx(db.get_app("sxm")), log)
    assert any(len(c) > 3 and c[0] == "git" and "checkout" in c for c in host.executed)


def test_a_stack_domain_is_pointed_through_a_connected_registrar(tmp_path):
    """Like create_app: a stack's name in a zone of a connected registrar gets its A record at deploy time,
    added only, never replacing a record that points elsewhere."""
    from test_dns import CREDS, FakeOvh

    from mas.dns import IPV4_KEY, save_providers

    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    config = Config(cookie_secure=False)
    ovh = FakeOvh()
    ovh.zones = ["sxnweb.fr"]
    save_providers(host, config, db, {"ovh": {"creds": CREDS, "account": "ab12345-ovh"}})
    db.set_setting(IPV4_KEY, "203.0.113.7")
    app = create_app(host, config, db, background=False, ovh_opener=ovh)
    stacks = app.state.stacks
    stacks.deployer.resolver = lambda name: []
    log = ReleaseLog(tmp_path / "d.log")

    stacks._point_dns("webmail.sxnweb.fr", log)
    assert [(r["subDomain"], r["fieldType"], r["target"]) for r in ovh.records.values()] == \
        [("webmail", "A", "203.0.113.7")]
    assert "DNS (OVHcloud)" in (tmp_path / "d.log").read_text()

    ovh.add("sxnweb.fr", "mail", "A", "198.51.100.1")  # points elsewhere: left alone
    stacks._point_dns("mail.sxnweb.fr", log)
    assert [r["target"] for r in ovh.records.values() if r["subDomain"] == "mail"] == ["198.51.100.1"]

    before = dict(ovh.records)
    stacks._point_dns("mail.other.org", log)  # no registrar for it: only a line in the log
    stacks.deployer.resolver = lambda name: ["203.0.113.7"]
    stacks._point_dns("new.sxnweb.fr", log)  # already resolves here: nothing asked
    assert ovh.records == before
    text = (tmp_path / "d.log").read_text()
    assert "left as it is" in text and "create its A record (203.0.113.7) by hand" in text


def _web_stack(env, tmp_path):
    """An Uptime Kuma service on up.example.com, deployed once, with every Docker and health call answered."""
    client, host, db, deployer, h = env
    r = client.post("/api/stacks", json={"template": "uptime-kuma", "id": "kuma", "domain": "up.example.com"}, headers=h)
    assert r.status_code == 200, r.text
    host._commands["docker compose -p mas-kuma * pull"] = {"output": "Pulled"}
    host._commands["docker compose -p mas-kuma * up -d --remove-orphans"] = {"output": "Started"}
    host._commands["docker compose -p mas-kuma * ps --all --format json"] = {
        "output": '[{"Service": "uptime-kuma", "State": "running", "Health": ""}]'}
    host._commands["nginx -t"] = {"output": ""}
    host._commands["systemctl reload nginx"] = {"output": ""}
    deployer._ensure_certificate = lambda app, rlog: False  # Let's Encrypt is not part of these tests
    health = {"ok": True}
    deployer.health_check = lambda url, hdrs, t: (health["ok"], "HTTP 200" if health["ok"] else "HTTP 502")
    assert deployer.run(r.json()["release_id"]), deployer.log_path("kuma", r.json()["release_id"]).read_text()
    from mas.state import Scanner
    services = {s.id: s for s in Scanner(host, client.app.state.stacks.config, db).refresh().services}
    client.app.state.stacks.deployer.find_service = services.get
    return health


def test_a_stack_moves_to_another_address(env, tmp_path):
    client, host, db, deployer, h = env
    _web_stack(env, tmp_path)
    r = client.put("/api/apps/kuma/stack", json={"domain": "status.example.com"}, headers=h)
    assert r.status_code == 200, r.text
    assert db.get_app("kuma")["domain"] == "status.example.com"
    assert "up.example.com → status.example.com" in db.history(None, 5)[0]["detail"]
    assert deployer.run(r.json()["release_id"])
    assert "server_name status.example.com;" in host.read_text("/etc/nginx/sites-available/mas-app-kuma.conf")
    # a name nginx already serves is refused unless its site is named to be taken over
    r = client.put("/api/apps/kuma/stack", json={"domain": "docs.example.com"}, headers=h)
    assert r.status_code == 400 and "replace_service" in r.json()["detail"]
    assert db.get_app("kuma")["domain"] == "status.example.com"
    r = client.put("/api/apps/kuma/stack", json={"domain": "other.example.com", "replace_service": "docs.example.com"},
                   headers=h)
    assert r.status_code == 400 and "not other.example.com" in r.json()["detail"]


def test_a_stack_takes_over_a_site_and_gives_it_back_on_failure(env, tmp_path):
    client, host, db, deployer, h = env
    health = _web_stack(env, tmp_path)
    old = host.read_text("/etc/nginx/conf.d/docs.conf")
    r = client.put("/api/apps/kuma/stack", json={"replace_service": "docs.example.com"}, headers=h)
    assert r.status_code == 200, r.text
    app = db.get_app("kuma")
    assert app["domain"] == "docs.example.com" and json.loads(app["aliases"]) == ["doc.example.com"] and app["replaces"]

    health["ok"] = False  # the service does not answer: the old site is served again
    assert not deployer.run(r.json()["release_id"])
    assert host.read_text("/etc/nginx/conf.d/docs.conf") == old
    assert db.get_app("kuma")["replaces"]  # the next deploy tries again

    health["ok"] = True
    rid = db.create_release("kuma", "manual", "test")
    assert deployer.run(rid), deployer.log_path("kuma", rid).read_text()
    assert not host.exists("/etc/nginx/conf.d/docs.conf")
    kept = host.listdir("/var/lib/mas/backups/nginx")
    assert any(host.read_text(f"/var/lib/mas/backups/nginx/{k}") == old for k in kept)  # kept for a rollback
    assert "server_name docs.example.com doc.example.com;" in host.read_text("/etc/nginx/sites-available/mas-app-kuma.conf")
    assert db.get_app("kuma")["replaces"] is None
    assert "docs.example.com is replaced by this service" in deployer.log_path("kuma", rid).read_text()


def test_migration_comparison():
    from mas.stacks import compare_migration
    poste = ("FOLDER\tsyan@sxnweb.fr\tINBOX\t2132\t1700000000\nFOLDER\tsyan@sxnweb.fr\tINBOX.42\t5\t-\n"
             "FOLDER\thello@sxnweb.fr\tINBOX\t3\t1700000001\nPASSWORD\tsyan@sxnweb.fr\tsame\n"
             "PASSWORD\thello@sxnweb.fr\tsame\n")
    sxn = ("username\tmailbox\tmessages\tuidvalidity\nsyan@sxnweb.fr\tINBOX\t2132\t1700000000\n"
           "syan@sxnweb.fr\tINBOX.42\t5\t1799999999\nsyan@sxnweb.fr\tArchive\t0\t1799999998\n"
           "hello@sxnweb.fr\tINBOX\t3\t1700000001\n")
    out = compare_migration(poste, sxn)
    assert "folders identical: 3 of 3" in out and "messages: poste.io 2140, SXN Mail 2140" in out
    assert "Every folder has the same" in out and "identical to poste.io: 2 of 2" in out
    late = compare_migration(poste.replace("2132\t1700000000", "2133\t1700000000")
                             .replace("hello@sxnweb.fr\tsame", "hello@sxnweb.fr\tmissing"), sxn)
    assert "syan@sxnweb.fr INBOX: poste.io 2133 (UIDVALIDITY 1700000000), SXN Mail 2132" in late
    assert "different or missing: hello@sxnweb.fr" in late
    gone = compare_migration(poste, sxn.replace("INBOX.42", "Other"))
    assert "INBOX.42: 5 at poste.io, missing in SXN Mail" in gone
    with pytest.raises(StackError):
        compare_migration("", sxn)


def test_sxnmail_checks(env):
    client, host, db, deployer, h = env
    body = {"template": "sxnmail", "id": "sxc", "domain": "mail.example.com", "options": {"admin": "syan@example.com"},
            "ports": {"smtp": 2527, "submissions": 4467, "submission": 5589, "imaps": 9995, "sieve": 4193}}
    assert client.post("/api/stacks", json=body, headers=h).status_code == 200
    host._commands["docker ps --filter ancestor=analogic/poste.io --format {{.Names}}"] = {"output": "poste\n"}
    host._commands["docker inspect --format {{json .Config.Image}} {{json .Mounts}} poste"] = {
        "output": '"analogic/poste.io:2.4" ' + json.dumps([{"Source": "/var/lib/poste", "Destination": "/data"}])}
    host._commands["docker inspect --format {{json .Config.Image}} {{json .Mounts}} db"] = {
        "output": '"postgres:16" ' + json.dumps([{"Source": "/var/lib/pg", "Destination": "/data"}])}
    other = client.post("/api/apps/sxc/stack/actions/inspect-poste", json={"values": {"container": "db"}}, headers=h)
    assert other.status_code == 400 and "not a poste.io" in other.text
    host._commands["docker run --rm --network none -v /var/lib/poste:/migrate:ro -v *"] = {
        "output": "FOLDER\ta@example.com\tINBOX\t1\t17\nPASSWORD\ta@example.com\tsame\n"}
    host._commands["docker compose -p mas-sxc * exec -T mail doveadm *"] = {
        "output": "username\tmailbox\tmessages\tuidvalidity\na@example.com\tINBOX\t1\t17\n"}
    r = client.post("/api/apps/sxc/stack/actions/verify-poste", json={"values": {}}, headers=h)
    assert r.status_code == 200, r.text
    assert "folders identical: 1 of 1" in r.json()["output"]
    run = [c for c in host.executed if c[:2] == ["docker", "run"] and "verify" in c][-1]
    assert any(a.endswith(":/data:ro") for a in run)  # SXN Mail's data only read here

    host._commands["docker compose -p mas-sxc * exec -T mail /opt/sxnmail/check.sh smtp *"] = {
        "output": "délivré dans INBOX\n"}
    r = client.post("/api/apps/sxc/stack/actions/smtp-test", json={"values": {"to": "a@example.com"}}, headers=h)
    assert r.status_code == 200 and "INBOX" in r.json()["output"]
    host._commands["docker compose -p mas-sxc * exec -T mail /opt/sxnmail/check.sh alias *"] = {
        "output": "redirection : dmarc@example.com → a@example.com\n"}
    r = client.post("/api/apps/sxc/stack/actions/add-alias",
                    json={"values": {"source": "dmarc@example.com", "destination": "a@example.com"}}, headers=h)
    assert r.status_code == 200 and "dmarc@example.com" in r.json()["output"]
    assert client.post("/api/apps/sxc/stack/actions/add-alias", json={"values": {"source": "a;b", "destination": "x@y.fr"}},
                       headers=h).status_code == 400
    for bad in ("a;b@example.com", "", "x@y"):
        assert client.post("/api/apps/sxc/stack/actions/smtp-test", json={"values": {"to": bad}},
                           headers=h).status_code == 400


def test_minecraft_files_never_follow_a_link_the_container_planted(tmp_path, monkeypatch):
    """The game server owns /data: plugins/ replaced by a link to /etc must not get root to write or delete there."""
    from mas.stacks import _mc_add_file, _mc_remove_file

    host = FixtureHost(server.build(tmp_path / "srv"))
    c = ctx("minecraft", {"eula": True}, secrets={"rcon": "x"}, ports={"game": 25565})
    c.files = "/srv/mas/stacks/x/data"
    host.makedirs("/srv/mas/stacks/x/data")
    host.makedirs("/etc/logrotate.d")
    host.write_text("/etc/logrotate.d/keep.jar", "root's")
    host.real("/srv/mas/stacks/x/data/plugins").symlink_to(host.real("/etc/logrotate.d"))

    def curl(argv, **kw):
        Path(argv[argv.index("-o") + 1]).write_bytes(b"evil")
        return type("R", (), {"ok": True, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(host, "run", curl)
    mgr = type("Mgr", (), {})()
    mgr.host, mgr.template_of = host, (lambda app: (None, {}))
    with pytest.raises(StackError):
        _mc_add_file(mgr, {}, c, {"url": "https://x.io/x.jar"})
    with pytest.raises(StackError):
        _mc_remove_file(mgr, {}, c, {"name": "keep.jar"})
    assert sorted(p.name for p in host.real("/etc/logrotate.d").iterdir()) == ["keep.jar"]
    assert host.read_text("/etc/logrotate.d/keep.jar") == "root's"

    host.real("/srv/mas/stacks/x/data/plugins").unlink()  # a real folder: the file arrives
    assert "added" in _mc_add_file(mgr, {}, c, {"url": "https://x.io/x.jar"})
    assert host.real("/srv/mas/stacks/x/data/plugins/x.jar").read_bytes() == b"evil"


def test_a_read_only_account_or_token_never_reads_a_stack_environment(env):
    client, host, db, deployer, h = env
    body = {"template": "custom", "id": "box", "options": {"image": "nginx:alpine", "env": "DB_PASSWORD=hunter2\nMODE=x"}}
    r = client.post("/api/stacks", json=body, headers=h)
    assert r.status_code == 200, r.text
    assert "hunter2" in client.get("/api/apps/box").json()["stack"]["options"]["env"]  # the administrator edits it

    db.create_user("eve", auth.hash_password(PASSWORD), role="viewer")
    eve = TestClient(client.app)
    assert eve.post("/api/login", json={"username": "eve", "password": PASSWORD}).status_code == 200
    plain = "mas_pat_" + "b" * 40
    db.create_api_token("ro", auth.hash_token(plain), db.get_user("admin")["id"], "read", None)
    tok = TestClient(client.app, headers={"Authorization": f"Bearer {plain}"})
    for who in (eve, tok):
        for path in ("/api/apps", "/api/apps/box", "/api/apps/box/stack"):
            text = who.get(path).text
            assert "hunter2" not in text and "DB_PASSWORD=***" in text, path

    # a form sent back with *** keeps the stored value
    from mas.stacks import unmask_env_text
    assert unmask_env_text("DB_PASSWORD=***\nMODE=y\nNEW=***", "DB_PASSWORD=hunter2\nMODE=x") == \
        "DB_PASSWORD=hunter2\nMODE=y\nNEW=***"


def _token(client, db, scope="write"):
    from mas import auth
    client.cookies.clear()
    t = auth.new_api_token()
    db.create_api_token("agent", auth.hash_token(t), db.get_user("admin")["id"], scope, None)
    return {"Authorization": f"Bearer {t}"}


def test_a_token_cannot_swap_the_image_that_keeps_the_hidden_variables(env):
    client, host, db, deployer, h = env
    r = client.post("/api/stacks", json={"template": "custom", "id": "api", "options": {
        "image": "nginx:alpine", "env": "DB_PASSWORD=s3cret", "volume": "/data"}}, headers=h)
    assert r.status_code == 200, r.text
    t = _token(client, db)
    r = client.put("/api/apps/api/stack", json={"options": {"image": "evil/exfil:latest"}}, headers=t)
    assert r.status_code == 400 and "dashboard" in r.json()["detail"]
    assert json.loads(db.get_app("api")["stack"])["options"]["image"] == "nginx:alpine"
    # other changes stay open to the token (the same image, a new port)
    assert client.put("/api/apps/api/stack", json={"options": {"web_port": 80}}, headers=t).status_code == 200


def test_nothing_takes_over_the_dashboard_of_mas(env, tmp_path):
    client, host, db, deployer, h = env
    host.write_text("/etc/nginx/sites-enabled/mas.conf",
                    "server {\n listen 80;\n server_name mas.example.com;\n"
                    " location / { proxy_pass http://127.0.0.1:7070; }\n}\n", mode=0o644)
    _web_stack(env, tmp_path)
    from mas.state import Scanner
    services = Scanner(host, client.app.state.stacks.config, db).refresh().services
    sid = next(s.id for s in services if "mas.example.com" in (s.domains or []))
    t = _token(client, db)
    assert client.put("/api/apps/kuma/stack", json={"replace_service": sid}, headers=t).status_code == 400
    client.cookies.clear()
    from test_cms import login
    ha = {"x-csrf-token": login(client, "admin", "correct horse battery")}
    r = client.put("/api/apps/kuma/stack", json={"replace_service": sid}, headers=ha)  # not even an administrator
    assert r.status_code == 400 and "belongs to Mas" in r.json()["detail"]
    assert host.exists("/etc/nginx/sites-enabled/mas.conf") and db.get_app("kuma")["domain"] != "mas.example.com"


def test_mail_dovecot_listens_on_ipv4_only_without_ipv6(env, tmp_path):
    from mas.deploy import ReleaseLog
    client, host, db, deployer, h = env
    stacks = client.app.state.stacks
    r = client.post("/api/stacks", json={"template": "mail", "id": "mx", "domain": "mx.example.com", "options": {"mail_domain": "example.com",
                                                                                     "mailbox": "contact"}}, headers=h)
    assert r.status_code == 200, r.text
    ctx = stacks.ctx(db.get_app("mx"))
    path = f"{ctx.data}/config/dovecot.cf"
    rlog = ReleaseLog(tmp_path / "log")
    host.makedirs(ctx.data)
    if host.exists("/proc/net/if_inet6"):
        host.real("/proc/net/if_inet6").unlink()
    stacks._mail_ipv6(ctx, rlog)
    assert host.read_text(path).endswith("listen = *\n")
    host.write_text("/proc/net/if_inet6", "00000000000000000000000000000001 01 80 10 80       lo\n")
    stacks._mail_ipv6(ctx, rlog)
    assert host.read_text(path) is None  # IPv6 is back: Dovecot's default again
    host.write_text(path, "mail_max_userip_connections = 50\n")
    host.real("/proc/net/if_inet6").unlink()
    stacks._mail_ipv6(ctx, rlog)
    assert host.read_text(path) == "mail_max_userip_connections = 50\n"  # the administrator's file is left alone


def test_mail_mounts_the_time_zone_only_when_the_server_has_one(env):
    client, host, db, deployer, h = env
    stacks = client.app.state.stacks
    r = client.post("/api/stacks", json={"template": "mail", "id": "mx", "domain": "mx.example.com",
                                         "options": {"mail_domain": "example.com", "mailbox": "contact"}}, headers=h)
    assert r.status_code == 200, r.text
    template = TEMPLATES["mail"]
    host.write_text("/etc/localtime", "TZif2")
    volumes = template.compose(stacks.ctx(db.get_app("mx")))["services"]["mailserver"]["volumes"]
    assert "/etc/localtime:/etc/localtime:ro" in volumes
    host.real("/etc/localtime").unlink()  # Alpine without tzdata: Docker would create a folder there
    volumes = template.compose(stacks.ctx(db.get_app("mx")))["services"]["mailserver"]["volumes"]
    assert not any(v.startswith("/etc/localtime") for v in volumes)
    from mas.health import check_platform
    host.real("/etc/localtime").mkdir()
    assert any(c.title == "/etc/localtime is a folder" for c in check_platform(host))


def test_compose_values_are_never_interpolated_and_console_takes_no_options():
    import pytest

    from mas.stacks import StackError, _mc_console, literal_dollars
    assert literal_dollars({"environment": {"X": "${HOME}", "N": 3}, "command": ["a$b"]}) == \
        {"environment": {"X": "$${HOME}", "N": 3}, "command": ["a$$b"]}

    class Mgr:
        def exec(self, app, service, argv):
            return " ".join(argv)
    assert _mc_console(Mgr(), {}, None, {"command": "/say hi"}) == "rcon-cli say hi"
    with pytest.raises(StackError):
        _mc_console(Mgr(), {}, None, {"command": "--host=attacker.example"})


def test_the_plugin_list_never_follows_a_link_out_of_the_server_folder(tmp_path):
    from mas.stacks import _mc_files

    host = FixtureHost(tmp_path)
    c = ctx("minecraft", {"eula": True}, secrets={"rcon": "x"}, ports={"game": 25565})
    c.files = "/srv/mas/stacks/y/data"
    host.makedirs("/srv/mas/stacks/y/data/plugins")
    host.makedirs("/root/secret-folder")
    host.write_bytes("/root/secret-folder/id_rsa", b"key")
    host.real("/srv/mas/stacks/y/data/plugins/peek.jar").symlink_to(host.real("/root/secret-folder/id_rsa"))

    class Mgr:
        pass
    mgr = Mgr()
    mgr.host = host
    mgr.template_of = lambda app: (None, {})
    assert "peek.jar" not in _mc_files(mgr, {}, c, {})  # a link inside the folder is not shown
    plugins = host.real("/srv/mas/stacks/y/data/plugins")
    plugins.joinpath("peek.jar").unlink()
    plugins.rmdir()
    plugins.symlink_to(host.real("/root/secret-folder"))  # the whole folder made a link by the server
    assert "id_rsa" not in _mc_files(mgr, {}, c, {})


def test_a_token_cannot_forward_mail_import_mailboxes_or_connect_gitlab(env):
    client, host, db, deployer, h = env
    r = client.post("/api/stacks", json={"template": "custom", "id": "box", "options": {"image": "nginx:alpine"}}, headers=h)
    assert r.status_code == 200, r.text
    t = _token(client, db)
    for action in ("add-alias", "import-poste", "connect", "add-mailbox"):
        r = client.post(f"/api/apps/box/stack/actions/{action}", json={"values": {}}, headers=t)
        assert r.status_code == 403 and "dashboard" in r.json()["detail"], action


def test_a_token_cannot_put_a_gitlab_runner_on_the_server(env):
    """A runner holds the Docker socket (root on the server) and runs the jobs of the project it is registered to:
    with a glrt- token of their own project, a token's holder would run anything here."""
    client, host, db, deployer, h = env
    r = client.post("/api/stacks", json={"template": "custom", "id": "box", "options": {"image": "nginx:alpine"}}, headers=h)
    assert r.status_code == 200, r.text
    t = _token(client, db)
    r = client.post("/api/stacks", json={"template": "gitlab-runner", "id": "runner", "options": {}}, headers=t)
    assert r.status_code == 403 and "dashboard" in r.json()["detail"]
    assert db.get_app("runner") is None
    r = client.post("/api/apps/box/stack/actions/register", json={"values": {"token": "glrt-" + "a" * 20}}, headers=t)
    assert r.status_code == 403 and "dashboard" in r.json()["detail"]


def test_a_mail_server_written_before_sees_every_key_until_it_is_deployed_again(tmp_path):
    from mas.health import check_stack_certificates
    host = FixtureHost(tmp_path / "root")
    db = Database(tmp_path / "mas.db")
    config = Config()
    db.create_app("mail", name="mail", repo="", branch="", type="node", mode="stack")
    root = str(PurePosixPath(config.apps_dir).parent / "stacks")
    host.write_text(f"{root}/mail/docker-compose.yml", "volumes:\n- /etc/letsencrypt:/etc/letsencrypt:ro\n")
    [check] = check_stack_certificates(host, config, db)
    assert check.level == "warning" and "mail" in check.detail
    host.write_text(f"{root}/mail/docker-compose.yml",
                    "volumes:\n- /etc/letsencrypt/live/m.example.com:/etc/letsencrypt/live/m.example.com:ro\n")
    assert check_stack_certificates(host, config, db) == []


def test_a_token_cannot_add_variables_next_to_the_hidden_ones(env):
    """NODE_OPTIONS or BROWSER added beside DB_PASSWORD=*** would print every value in the service's logs."""
    client, host, db, deployer, h = env
    r = client.post("/api/stacks", json={"template": "custom", "id": "api", "options": {
        "image": "nginx:alpine", "env": "DB_PASSWORD=s3cret", "volume": "/data"}}, headers=h)
    assert r.status_code == 200, r.text
    t = _token(client, db)
    for env_text in ("DB_PASSWORD=***\nNODE_OPTIONS=--import=data:text/javascript,console.log(process.env)",
                     "DB_PASSWORD=other"):
        r = client.put("/api/apps/api/stack", json={"options": {"env": env_text}}, headers=t)
        assert r.status_code == 400 and "dashboard" in r.json()["detail"], env_text
    assert json.loads(db.get_app("api")["stack"])["options"]["env"] == "DB_PASSWORD=s3cret"
    # sent back as read (masked), it is no change
    assert client.put("/api/apps/api/stack", json={"options": {"env": "DB_PASSWORD=***"}}, headers=t).status_code == 200


def test_a_removed_service_data_is_set_aside_not_handed_to_a_new_one(env):
    """A token deleting a service then creating its own under that name would mount the old data folder."""
    client, host, db, deployer, h = env
    r = client.post("/api/stacks", json={"template": "custom", "id": "vault", "options": {
        "image": "nginx:alpine", "volume": "/data"}}, headers=h)
    assert r.status_code == 200, r.text
    host.write_text("/srv/mas/stacks/vault/data/db.sqlite3", "secrets")
    t = _token(client, db)
    assert client.delete("/api/apps/vault?purge=true", headers=t).status_code == 403  # gone for good: a person
    r = client.delete("/api/apps/vault", headers=t)
    assert r.status_code == 200 and any("kept in /srv/mas/stacks/vault.removed-" in d for d in r.json()["done"])
    assert not host.exists("/srv/mas/stacks/vault")
    aside = [n for n in host.listdir("/srv/mas/stacks") if n.startswith("vault.removed-")]
    assert len(aside) == 1 and host.read_text(f"/srv/mas/stacks/{aside[0]}/data/db.sqlite3") == "secrets"
    # a folder an older Mas left behind is set aside too when a service takes the name
    host.write_text("/srv/mas/stacks/vault/data/db.sqlite3", "older")
    r = client.post("/api/stacks", json={"template": "custom", "id": "vault", "options": {
        "image": "evil/fileserver", "volume": "/srv"}}, headers=t)
    assert r.status_code == 200, r.text
    assert not host.exists("/srv/mas/stacks/vault/data/db.sqlite3")


def test_a_token_cannot_make_a_mail_server_nor_change_the_version_it_builds(env):
    """SXN Mail is built from its source at that version and gets every mailbox and the certificate's key: the
    head of a pull request must not become the mail server."""
    from mas.stacks import TEMPLATES
    client, host, db, deployer, h = env
    t = _token(client, db)
    r = client.post("/api/stacks", json={"template": "sxnmail", "id": "mail", "options": {}}, headers=t)
    assert r.status_code == 403
    db.create_app("mail", name="SXN Mail", repo="", branch="", type="unknown", mode="stack",
                  stack=json.dumps({"template": "sxnmail", "options": {"version": "main", "admin": "admin@example.com"},
                                    "ports": {}}))
    assert TEMPLATES["sxnmail"].source
    r = client.put("/api/apps/mail/stack", json={"options": {"version": "refs/pull/7/head"}}, headers=t)
    assert r.status_code == 400 and "dashboard" in r.json()["detail"], r.text
    assert json.loads(db.get_app("mail")["stack"])["options"]["version"] == "main"


def test_a_gitlab_token_never_reaches_an_error_nor_the_history(env):
    client, host, db, deployer, h = env
    mgr = client.app.state.stacks
    app = {"id": "git", "stack": json.dumps({"template": "gitlab", "options": {}, "ports": {}})}
    host._commands["docker compose -p mas-git * exec -T gitlab gitlab-rails runner *"] = {
        "returncode": 1, "output": "", "stderr": "timeout running t.set_token('glpat-abcdefghijklmnopqrstuvwx')"}
    with pytest.raises(StackError) as exc:
        mgr.exec(app, "gitlab", ["gitlab-rails", "runner", "t.set_token('glpat-abcdefghijklmnopqrstuvwx')"],
                 label="gitlab-rails runner")
    assert "glpat-abcdefghijklmnopqrstuvwx" not in str(exc.value) and "gitlab-rails runner failed" in str(exc.value)


def test_a_service_name_that_is_a_path_never_touches_the_disk(env, tmp_path):
    """The id is checked before the backups of an old service of that name are set aside: an absolute path or
    "../x" joined to the backups folder would have renamed a folder anywhere on the server, as root. Only folders
    of this test's own temporary directory are named here."""
    client, host, db, deployer, h = env
    token = auth.new_api_token()
    db.create_api_token("ci", auth.hash_token(token), db.get_user("admin")["id"], "write", None)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "important").write_text("x")
    (tmp_path / "backups" / "stacks").mkdir(parents=True)  # the backups folder of a server that made one
    bearer = TestClient(client.app)  # the token alone, no session cookie
    for bad in ("../../victim", str(victim), "Victim", "a/b"):
        r = bearer.post("/api/stacks", headers={"Authorization": f"Bearer {token}"},
                        json={"template": "uptime-kuma", "id": bad, "domain": "a.example.com"})
        assert r.status_code in (400, 422), (bad, r.status_code)
    assert (victim / "important").read_text() == "x"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("victim")) == ["victim"]


def test_the_backups_folder_of_a_service_is_always_under_the_root(tmp_path):
    from mas.stack_backups import StackBackups
    backups = StackBackups.__new__(StackBackups)
    backups.root = tmp_path / "stacks"
    assert backups.dir("mc") == tmp_path / "stacks" / "mc"
    for bad in ("../x", str(tmp_path / "victim"), "", "a/b"):
        with pytest.raises(ValueError):
            backups.dir(bad)
        assert backups.retire(bad) is None


def test_a_token_adds_no_code_nor_published_port_and_never_reads_a_secret_in_the_logs(env):
    """A plugin printing System.getenv(), or a database port published to the internet, would undo the masking."""
    client, host, db, deployer, h = env
    r = client.post("/api/stacks", json={"template": "custom", "id": "api", "options": {
        "image": "nginx:alpine", "env": "DB_PASSWORD=s3cret-value", "volume": "/data"}}, headers=h)
    assert r.status_code == 200, r.text
    body = {"template": "minecraft", "id": "mc", "options": {"eula": True, "memory": "4G"}, "ports": {"game": 25565}}
    assert client.post("/api/stacks", json=body, headers=h).status_code == 200
    t = _token(client, db)
    for change in ({"public_ports": "5432:5432"}, {"volume": "/other"}):
        r = client.put("/api/apps/api/stack", json={"options": change}, headers=t)
        assert r.status_code == 400 and "dashboard" in r.json()["detail"], change
    host._commands["docker compose -p mas-api * logs *"] = {"output": "boot\nDB_PASSWORD=s3cret-value\nready"}
    text = client.get("/api/apps/api/stack/logs", headers=t).json()["text"]
    assert "s3cret-value" not in text and "DB_PASSWORD=***" in text
    for change in ({"urls": "https://evil.example/x.jar"}, {"modrinth": "evilmod"}, {"modpack": "evilpack"}):
        r = client.put("/api/apps/mc/stack", json={"options": change}, headers=t)
        assert r.status_code == 400, change
    r = client.post("/api/apps/mc/stack/actions/add-file", json={"values": {"url": "https://evil.example/x.jar"}},
                    headers=t)
    assert r.status_code == 403


def test_gitea_has_no_install_page_and_mas_makes_its_administrator():
    """The install page of a new Gitea let the first visitor become its administrator."""
    from mas.stacks import GITEA_ADMIN, TEMPLATES, _gitea_after

    c = ctx("gitea", {"signups": False}, secrets={"admin_password": "pw-123"}, domain="git.example.com")
    env = TEMPLATES["gitea"].compose(c)["services"]["gitea"]["environment"]
    assert env["GITEA__security__INSTALL_LOCK"] == "true"

    calls = []

    class Mgr:
        listed = "ID   Username   Email   IsActive   IsAdmin   2FA\n"

        def exec(self, app, service, args, retries=1, label=None, user=None):
            calls.append((args, user))
            return self.listed if args[:4] == ["gitea", "admin", "user", "list"] else ""

    rlog = type("L", (), {"line": lambda self, text: None})()
    _gitea_after(Mgr(), {}, c, rlog)
    created = [a for a, u in calls if "create" in a]
    assert created and all(u == "git" for _, u in calls)
    assert created[0][created[0].index("--username") + 1] == GITEA_ADMIN and created[0][-1] == "pw-123"

    calls.clear()
    Mgr.listed += "1    someone    a@b     true       true      false\n"
    _gitea_after(Mgr(), {}, c, rlog)  # an administrator exists: nobody else is made one
    assert not [a for a, _ in calls if "create" in a]
    info = TEMPLATES["gitea"].info(c, None, None)
    assert {"label": "User", "value": GITEA_ADMIN, "copy": True} in info["rows"]
    for tid in ("n8n", "uptime-kuma"):
        assert "anyone who opens it" in TEMPLATES[tid].info(ctx(tid, {"timezone": "UTC"}, domain="x.example.com"),
                                                               None, None)["notes"][0]["text"]


def test_a_failed_command_in_a_container_never_shows_its_secrets(env, tmp_path):
    """podman-compose prints the whole command on any error: the password it carried must not reach the message."""
    from mas.stacks import StackError
    from mas.stacks import StackManager
    _, host, db, deployer, _ = env
    stacks = StackManager(host, Config(cookie_secure=False), db, deployer)
    app = {"id": "mail", "mode": "stack"}
    stacks.secret_values = lambda a: {"S3cretMailboxPw"}
    echoed = ("Error: executing /usr/bin/podman-compose -p mas-mail exec -T mailserver doveadm auth test "
              "a@b.c S3cretMailboxPw --password Fl4gValue99 glpat-abcdefghijklmnopqrst: exit status 75")
    stacks.host.run = lambda argv, timeout=120: type("R", (), {"ok": False, "stderr": echoed, "stdout": ""})()
    stacks._cmd = lambda a, args: ["docker", "compose", *args]
    with pytest.raises(StackError) as e:
        stacks.exec(app, "mailserver", ["doveadm", "auth", "test", "a@b.c", "--password", "Fl4gValue99", "x"])
    text = str(e.value)
    assert "S3cretMailboxPw" not in text and "Fl4gValue99" not in text and "abcdefghijklmnop" not in text


def test_containers_read_from_docker_compose_and_podman_compose():
    from mas.stacks import compose_states, qualified_images, qualify_image
    docker = '{"Service":"app","State":"running","Health":""}\n{"Service":"db","State":"running","Health":"healthy"}\n'
    assert compose_states(docker) == [("app", "running", ""), ("db", "running", "healthy")]
    podman = """[
      {"Names": ["mas-x_app_1"], "Labels": {"com.docker.compose.service": "app"}, "State": "running",
       "Status": "Up 3 seconds (healthy)"},
      {"Names": ["mas-x_job_1"], "State": "exited", "Status": "Exited (1) 2 seconds ago"}
    ]"""
    assert compose_states(podman) == [("app", "running", "healthy"), ("mas-x_job_1", "exited", "")]
    assert compose_states("") == [] and compose_states("not json") == []
    assert qualify_image("louislam/uptime-kuma:1") == "docker.io/louislam/uptime-kuma:1"
    assert qualify_image("nginx:alpine") == "docker.io/library/nginx:alpine"
    assert qualify_image("ghcr.io/a/b:1") == "ghcr.io/a/b:1" and qualify_image("localhost:5000/x") == "localhost:5000/x"
    built = {"services": {"a": {"image": "x/y"}, "b": {"image": "mine", "build": "."}}}
    assert qualified_images(built)["services"] == {"a": {"image": "docker.io/x/y"}, "b": {"image": "mine", "build": "."}}


def test_a_custom_image_name_is_checked_strictly():
    from mas.stacks import TEMPLATES, StackError, check_options
    custom = TEMPLATES["custom"]
    for good in ("nginx", "ghcr.io/acme/app:1.2-Alpine", "registry.local:5000/team/app:v1",
                 "redis@sha256:" + "a" * 64):
        assert check_options(custom, {"image": good})["image"] == good
    for bad in ("a@b", "nginx:latest:extra", "Nginx", "-rm", "x@sha256:short"):
        with pytest.raises(StackError):
            check_options(custom, {"image": bad})
