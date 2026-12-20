"""Two Mas servers: A drives, B runs a copy of an app of A."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth, clusterseal
from mas.api import create_app
from mas.cluster import ClusterError, validate_address
from mas.config import Config
from mas.db import Database
from mas.deploy import ReleaseLog
from mas.envcrypt import decrypt_env, encrypt_env, load_fernet
from mas.host import FixtureHost

PASSWORD = "correct horse battery"
SHA = "a" * 40


class FakeGitHub:
    def installation_for(self, repo):
        return 7

    revoked = 0

    def clone_token(self, installation_id, repo):
        assert repo == "acme/web"

        def revoke():
            FakeGitHub.revoked += 1
        return "ghs_clone_token_for_b", revoke

    def commit(self, installation_id, repo, ref):
        return {"sha": ref, "message": "new version", "author": "Alice"}


def mas(tmp_path: Path, name: str, opener=None):
    host = FixtureHost(server.build(tmp_path / name / "srv"))
    db = Database(tmp_path / name / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    config = Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key")
    app = create_app(host, config, db, background=False, cluster_opener=opener)
    client = TestClient(app)
    csrf = client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]
    return client, app, db, host, {"X-CSRF-Token": csrf}


def sealed(client, token, method, path, body=None, primary="1:a"):
    """A call signed like the primary's (mas.clusterseal): (status, opened answer)."""
    h = auth_hash(token)
    authorization, data = clusterseal.seal_request(h, method, path, primary, body)
    headers = {"Authorization": authorization, "X-Mas-Primary": primary, "Content-Type": "application/json"}
    r = client.request(method, path, headers=headers, content=data)
    payload = r.json()
    return r.status_code, clusterseal.open_payload(h, payload) if r.status_code < 500 else payload


def auth_hash(token):
    from mas.cluster import hash_token
    return hash_token(token)


@pytest.fixture
def pair(tmp_path):
    b, b_app, b_db, b_host, bh = mas(tmp_path, "b")
    b_app.state.deployer._start_worker = lambda: None  # B's copies are checked, not built
    sent: list = []

    def opened(body):
        """What B reads: the bodies travel sealed with a key of the join token."""
        if not body:
            return None
        data = json.loads(body)
        if set(data) != {"sealed"}:
            return data
        with b_db.tx() as c:
            hashes = [r[0] for r in c.execute("SELECT token_hash FROM cluster_tokens")]
        for h in hashes:
            try:
                return clusterseal.open_payload(h, data)
            except ValueError:
                continue
        raise AssertionError("sealed with no token of B")

    def to_b(method, url, headers, body, timeout):
        assert url.startswith("https://mas-b.example.com/")
        sent.append((method, url, opened(body)))
        r = b.request(method, url.removeprefix("https://mas-b.example.com"), headers=headers, content=body)
        return r.status_code, r.json()

    a, a_app, a_db, a_host, ah = mas(tmp_path, "a", opener=to_b)
    a_app.state.deployer.github = lambda: FakeGitHub()
    a_app.state.deployer._start_worker = lambda: None
    return {"a": a, "a_app": a_app, "a_db": a_db, "ah": ah, "b": b, "b_app": b_app, "b_db": b_db, "bh": bh,
            "a_host": a_host, "sent": sent}


def test_private_addresses_only():
    assert validate_address("10.0.0.2") == "10.0.0.2" and validate_address("100.101.1.2") == "100.101.1.2"
    with pytest.raises(ClusterError):
        validate_address("203.0.113.9")


def test_join_overview_and_a_copy(pair):
    a, b, ah, bh = pair["a"], pair["b"], pair["ah"], pair["bh"]
    assert b.put("/api/cluster/self", json={"name": "b", "address": "203.0.113.9"}, headers=bh).status_code == 400
    assert b.put("/api/cluster/self", json={"name": "b", "address": "10.0.0.2"}, headers=bh).status_code == 200
    token = b.post("/api/cluster/tokens", json={"name": "from a"}, headers=bh).json()["token"]
    assert b.get("/api/cluster/self", headers={"Authorization": "Bearer masc_wrong"}).status_code == 401
    assert b.get("/api/cluster/self").status_code == 401  # no session nor token

    assert a.post("/api/cluster/servers", json={"url": "https://mas-b.example.com", "token": "masc_bad_token"},
                  headers=ah).status_code == 400
    added = a.post("/api/cluster/servers", json={"url": "https://mas-b.example.com/", "token": token}, headers=ah)
    assert added.status_code == 200 and added.json()["address"] == "10.0.0.2"
    view = a.get("/api/cluster").json()
    assert view["servers"][0]["info"]["name"] == "b" and view["servers"][0]["error"] is None
    assert token not in json.dumps(view) and token not in json.dumps(pair["a_db"].list_cluster_servers())

    # an app of A on B too
    db = pair["a_db"]
    fernet = load_fernet(pair["a_host"], "/etc/mas/secret.key")
    db.create_app("web", name="web", repo="acme/web", branch="main", installation_id=7, domain="web.example.com",
                  type="nextjs", port=7100, mode="managed", env=encrypt_env(fernet, {"API_KEY": "s3cr3t"}))
    r = a.put("/api/apps/web/cluster", json={"servers": [added.json()["id"]]}, headers=ah)
    assert r.status_code == 200, r.text
    log = ReleaseLog(Path(pair["a_db"].path).parent / "x.log")
    wait = pair["a_app"].state.deployer.spread(db.get_app("web"), SHA, log)
    for _ in range(100):  # the copies are asked in the background
        put = next((body for method, url, body in pair["sent"] if method == "PUT"), None)
        if put:
            break
        time.sleep(0.05)
    assert put["git_token"] == "ghs_clone_token_for_b" and put["spec"]["env"] == {"API_KEY": "s3cr3t"}
    copy = pair["b_db"].get_app("web")
    assert copy["bind"] == "10.0.0.2" and copy["replica_of"] and copy["domain"] is None and not copy["auto_deploy"]
    rid = pair["b_db"].list_releases("web", 1)[0]["id"]
    assert pair["b_app"].state.deployer.sources[rid].token(0) == "ghs_clone_token_for_b"
    pair["b_db"].update_release(rid, status="live")  # B built it
    assert wait() == [f"10.0.0.2:{copy['port']}"] and FakeGitHub.revoked == 1  # revoked once built
    # a build that fails here gives the lent token back at once, and only once
    lent = pair["a_app"].state.deployer.spread({**db.get_app("web"), "cluster": "[]"}, SHA, log)
    lent.abandon()
    assert FakeGitHub.revoked == 2 and lent() == [] and FakeGitHub.revoked == 2

    # B refuses to overwrite one of its own apps, and to delete it
    pair["b_db"].create_app("own", name="own", repo="acme/own", branch="main", type="node", port=7200)
    # the token itself never travelled: only signatures; it is refused as a bearer from now on
    assert all(token not in json.dumps(x) for x in pair["sent"])
    assert b.get("/api/cluster/self", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    body = {**put, "spec": {**put["spec"]}}
    assert sealed(b, token, "PUT", "/api/cluster/copies/own", body)[0] == 400
    assert sealed(b, token, "DELETE", "/api/cluster/copies/own")[0] == 400
    # variables from another server are checked like any others (names, one line each)
    for env in ({"A\nB": "1"}, {"A=B": "1"}, {"A": "x\ny"}):
        code, answer = sealed(b, token, "PUT", "/api/cluster/copies/web2", {**put, "spec": {**put["spec"], "env": env}})
        assert code == 400 and "invalid variables" in answer["detail"], env

    # leaving: the copy goes away on B
    assert a.delete(f"/api/cluster/servers/{added.json()['id']}", headers=ah).status_code == 200
    assert pair["b_db"].get_app("web") is None and json.loads(db.get_app("web")["cluster"] or "[]") == []


def test_traffic_per_backend(pair):
    a, ah, db, host = pair["a"], pair["ah"], pair["a_db"], pair["a_host"]
    db.add_cluster_server("b", "https://mas-b.example.com", "x", "10.0.0.2")
    db.create_app("web", name="web", repo="acme/web", branch="main", installation_id=7, domain="web.example.com",
                  type="nextjs", port=7100, mode="managed", cluster="[1]", cluster_backends='["10.0.0.2:7300"]')
    now = time.time()
    lines = [f"{now - 10:.3f} 127.0.0.1:7100 200 0.020", f"{now - 20:.3f} 10.0.0.2:7300 200 0.040",
             f"{now - 30:.3f} 10.0.0.2:7300 502 0.001", f"{now - 300:.3f} 127.0.0.1:7100 200 0.010",
             f"{now - 5:.3f} 10.0.0.2:7300, 127.0.0.1:7100 502, 200 0.300",  # retried here
             f"{now - 4000:.3f} 127.0.0.1:7100 200 0.010", "garbage"]
    host.write_text("/var/log/nginx/mas-app-web.upstream.log", "\n".join(lines) + "\n")
    r = a.get("/api/cluster/traffic").json()
    backends = {b["address"]: b for b in r["apps"][0]["backends"]}
    local, copy = backends["127.0.0.1:7100"], backends["10.0.0.2:7300"]
    assert local["server"] == "self" and local["requests_minute"] == 2 and local["requests_15min"] == 3
    assert copy["server"] == 1 and copy["requests_minute"] == 2 and copy["errors_15min"] == 1
    assert copy["avg_ms"] == 20 and local["configured"] and copy["configured"]
    stranger = TestClient(pair["a_app"])  # no session: a join token does not open the dashboard routes
    assert stranger.get("/api/cluster/traffic", headers={"Authorization": "Bearer masc_x"}).status_code == 401


def test_read_tail(tmp_path):
    from mas.host import Host
    (tmp_path / "log").write_bytes(b"first line\n" + b"x" * 50 + b"\nlast line\n")
    assert Host(tmp_path).read_tail("/log", 20) == b"last line\n"
    assert Host(tmp_path).read_tail("/log", 10_000).startswith(b"first line")


def test_traffic_follows_the_log(pair):
    app, db, host = pair["a_app"], pair["a_db"], pair["a_host"]
    db.create_app("web", name="web", repo="acme/web", branch="main", type="nextjs", port=7100, mode="managed",
                  domain="web.example.com")
    cluster, now = app.state.cluster, time.time()
    log = "/var/log/nginx/mas-app-web.upstream.log"
    host.write_text(log, f"{now - 2:.3f} 127.0.0.1:7100 200 0.010\n")
    first = cluster.traffic(now)["apps"][0]["backends"][0]
    assert first["requests_minute"] == 1
    assert cluster.traffic(now + 1) is cluster.traffic(now + 1)  # cached for a few seconds
    reads = []
    original = host.read_from
    host.read_from = lambda p, o, n: reads.append(o) or original(p, o, n)
    with open(host.real(log), "a") as fh:
        fh.write(f"{now:.3f} 127.0.0.1:7100 200 0.010\n")
    later = cluster.traffic(now + 10)["apps"][0]["backends"][0]
    assert later["requests_minute"] == 2 and reads == [len(f"{now - 2:.3f} 127.0.0.1:7100 200 0.010\n")]


def test_an_agent_has_no_dashboard(tmp_path):
    from mas.agent import create_agent_app
    from mas.cluster import validate_url
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    config = Config(secret_key_path="/etc/mas/secret.key", cluster_role="agent", cluster_address="10.0.0.7")
    app = create_agent_app(host, config, db)
    client = TestClient(app)
    assert client.get("/api/health").json() == {"ok": True, "role": "agent"}
    for path in ("/api/services", "/api/apps", "/api/cluster", "/", "/api/session"):
        assert client.get(path).status_code == 404  # nothing but the calls of the primary server
    token = app.state.cluster.create_token("primary")
    assert client.get("/api/cluster/self", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    code, info = sealed(client, token, "GET", "/api/cluster/self")
    assert code == 200 and info["address"] == "10.0.0.7"
    assert validate_url("http://10.0.0.7:7070") == "http://10.0.0.7:7070"
    for bad in ("http://203.0.113.4:7070", "http://mas.example.com", "ftp://10.0.0.7"):
        with pytest.raises(ClusterError):
            validate_url(bad)


def test_a_silent_server_gets_its_copies_moved(tmp_path):
    peers, down = {}, set()

    def route(method, url, headers, body, timeout):
        name = url.split("//")[1].split(".")[0]  # mas-b / mas-c
        if name in down:
            raise OSError("timed out")
        client = peers[name]
        r = client.request(method, "/" + url.split("/", 3)[3], headers=headers, content=body)
        return r.status_code, r.json()

    tokens = {}
    for name, addr in (("mas-b", "10.0.0.2"), ("mas-c", "10.0.0.3")):
        client, app, db, host, h = mas(tmp_path, name)
        app.state.deployer._start_worker = lambda: None
        client.put("/api/cluster/self", json={"name": name, "address": addr}, headers=h)
        tokens[name] = client.post("/api/cluster/tokens", json={"name": "a"}, headers=h).json()["token"]
        peers[name] = client
    a, a_app, db, a_host, ah = mas(tmp_path, "a", opener=route)
    a_app.state.deployer._start_worker = lambda: None
    ids = {n: a.post("/api/cluster/servers", json={"url": f"https://{n}.example.com", "token": tokens[n]},
                     headers=ah).json()["id"] for n in tokens}
    db.create_app("web", name="web", repo="acme/web", branch="main", installation_id=7, domain="web.example.com",
                  type="nextjs", port=7100, mode="managed", cluster=json.dumps([ids["mas-b"]]))
    cluster = a_app.state.cluster
    assert cluster.watch(now=1000) == []  # everybody answers
    down.add("mas-b")
    assert cluster.watch(now=1010) == [] and json.loads(db.get_app("web")["cluster"]) == [ids["mas-b"]]  # not yet
    notes = cluster.watch(now=1010 + 121)
    assert "copy moved (mas-b → mas-c)" in notes[0]
    assert json.loads(db.get_app("web")["cluster"]) == [ids["mas-c"]]
    assert db.list_releases("web", 1)[0]["trigger"] == "failover"  # the redeploy builds the copy on mas-c
    assert a.get("/api/cluster").json()["servers"][0]["down_for_s"] is not None
    # mas-b comes back with its old copy: removed there
    peers["mas-b"].app.state.cluster.db.create_app("web", name="web", repo="acme/web", branch="main", type="nextjs",
                                                   port=7300, mode="managed", replica_of=cluster.name(),
                                                   bind="10.0.0.2")
    down.clear()
    notes = cluster.watch(now=2000)
    assert any("old copy removed from mas-b" in n for n in notes)
    assert peers["mas-b"].app.state.cluster.db.get_app("web") is None


def test_a_server_takes_over_when_the_primary_is_gone(pair):
    a, b, ah, bh = pair["a"], pair["b"], pair["ah"], pair["bh"]
    a_app, b_app, a_db, b_db, a_host = pair["a_app"], pair["b_app"], pair["a_db"], pair["b_db"], pair["a_host"]
    b.put("/api/cluster/self", json={"name": "b", "address": "10.0.0.2"}, headers=bh)
    a.put("/api/cluster/self", json={"name": "a", "address": "10.0.0.1"}, headers=ah)
    token = b.post("/api/cluster/tokens", json={"name": "a"}, headers=bh).json()["token"]
    sid = a.post("/api/cluster/servers", json={"url": "https://mas-b.example.com", "token": token},
                 headers=ah).json()["id"]
    fernet = load_fernet(a_host, "/etc/mas/secret.key")
    a_db.create_app("web", name="web", repo="acme/web", branch="main", installation_id=7, domain="web.example.com",
                    type="nextjs", port=7100, mode="managed", aliases='["www.web.example.com"]',
                    env=encrypt_env(fernet, {"API_KEY": "s3cr3t"}), cluster=json.dumps([sid]))
    a_db.create_app("blog", name="blog", repo="acme/blog", branch="main", installation_id=7, domain="blog.example.com",
                    type="static", mode="managed")
    a_app.state.cluster.config.github_app_id = 42
    a_host.write_text(a_app.state.cluster.config.github_private_key_path, "-----BEGIN PRIVATE KEY-----\nx\n")
    # B runs a copy of web
    b_db.create_app("web", name="web", repo="acme/web", branch="main", type="nextjs", port=7300, mode="managed",
                    replica_of="a", bind="10.0.0.2")

    a_app.state.cluster.watch()  # sends its state
    state = b_app.state.cluster.stored_state()
    assert state["primary"]["name"] == "a" and {x["id"] for x in state["apps"]} == {"web", "blog"}
    assert "s3cr3t" not in (b_db.get_setting("cluster_state") or "")  # encrypted on B
    assert all(token not in json.dumps(x) for x in state["servers"])  # not its own join token

    # a server the administrator does not trust to take over gets nothing, and loses what it had
    assert a.put(f"/api/cluster/servers/{sid}/standby", json={"standby": False}, headers=ah).status_code == 200
    assert b_app.state.cluster.stored_state() is None
    a_app.state.cluster.watch()
    assert b_app.state.cluster.stored_state() is None
    assert a.get("/api/cluster").json()["servers"][0]["standby"] is False
    a.put(f"/api/cluster/servers/{sid}/standby", json={"standby": True}, headers=ah)
    a_app.state.cluster.watch()
    state = b_app.state.cluster.stored_state()
    assert state["primary"]["name"] == "a"

    with pytest.raises(ClusterError):  # A still answers: refused without --force
        b_app.state.cluster.promote(probe=lambda address: True)
    done = b_app.state.cluster.promote(probe=lambda address: False)
    assert done["epoch"] == 2 and set(done["apps"]) == {"web", "blog"}
    assert done["domains"] == ["blog.example.com", "web.example.com", "www.web.example.com"]
    web = b_db.get_app("web")
    assert web["replica_of"] is None and web["bind"] is None and web["domain"] == "web.example.com"
    assert web["port"] == 7300 and b_db.get_app("blog")["type"] == "static"  # the copy became the app
    assert b_db.get_user("admin") is not None
    assert "app_id = 42" in (pair["b_app"].state.cluster.host.read_text("/etc/mas/config.toml") or "")
    assert 'role = "primary"' in pair["b_app"].state.cluster.host.read_text("/etc/mas/config.toml")
    assert set(json.loads(b_db.get_setting("cluster_promoted_deploys"))) == {"web", "blog"}

    # the former primary comes back: B kept none of its join tokens, even with a made-up newer epoch
    assert b_db.list_cluster_tokens() == []
    for primary in ("1:a", "2:a", "3:a"):
        code, _ = sealed(b, token, "GET", "/api/cluster/self", primary=primary)
        assert code == 401


def test_join_tokens_are_rotated_so_a_former_primary_loses_them(pair):
    a, b, ah, bh = pair["a"], pair["b"], pair["ah"], pair["bh"]
    a_app, a_db, b_db = pair["a_app"], pair["a_db"], pair["b_db"]
    b.put("/api/cluster/self", json={"name": "b", "address": "10.0.0.2"}, headers=bh)
    token = b.post("/api/cluster/tokens", json={"name": "a"}, headers=bh).json()["token"]
    assert a.post("/api/cluster/servers", json={"url": "https://mas-b.example.com", "token": token},
                  headers=ah).status_code == 200
    # the primary swaps every server's token for one only it knows (what a promotion runs)
    assert a_app.state.cluster.rotate_tokens() == []
    assert sealed(b, token, "GET", "/api/cluster/self")[0] == 401
    assert a.get("/api/cluster").json()["servers"][0]["error"] is None  # drives B with the new one
    assert [t["name"] for t in b_db.list_cluster_tokens()] == ["a"]
    held = decrypt_env(load_fernet(pair["a_host"], "/etc/mas/secret.key"),
                       a_db.list_cluster_servers()[0]["token"])["token"]
    assert held != token
    # the token in use stays valid until the new one is first used: a lost answer locks no one out
    code, answer = sealed(b, held, "POST", "/api/cluster/tokens/rotate", {})
    fresh = answer["token"]
    assert code == 200 and fresh != held and len(b_db.list_cluster_tokens()) == 2
    assert sealed(b, held, "GET", "/api/cluster/self")[0] == 200
    assert sealed(b, fresh, "GET", "/api/cluster/self")[0] == 200
    assert sealed(b, held, "GET", "/api/cluster/self")[0] == 401
    assert len(b_db.list_cluster_tokens()) == 1


def test_the_primary_refuses_answers_that_are_not_sealed(tmp_path):
    def liar(method, url, headers, body, timeout):  # someone on the way answers in the clear
        return 200, {"name": "b", "address": "10.0.0.66", "version": "x"}

    a, a_app, a_db, a_host, ah = mas(tmp_path, "a", opener=liar)
    fernet = load_fernet(a_host, "/etc/mas/secret.key")
    a_db.add_cluster_server("b", "https://mas-b.example.com", encrypt_env(fernet, {"token": "masc_" + "x" * 40}),
                            "10.0.0.2")
    server = a_db.list_cluster_servers()[0]
    with pytest.raises(ClusterError, match="not sealed"):
        a_app.state.cluster.self_info(server)
    a.get("/api/cluster")
    assert a_db.list_cluster_servers()[0]["address"] == "10.0.0.2"  # the made-up address is not stored


def test_a_hostile_state_is_refused(pair):
    """The state becomes apps, units, nginx sites and accounts on promotion: checked like the dashboard does."""
    from mas.cluster import check_state
    b, bh, b_app = pair["b"], pair["bh"], pair["b_app"]
    b.put("/api/cluster/self", json={"name": "b", "address": "10.0.0.2"}, headers=bh)
    token = b.post("/api/cluster/tokens", json={"name": "a"}, headers=bh).json()["token"]
    app = {"id": "web", "name": "web", "repo": "acme/web", "branch": "main", "type": "nextjs",
           "domain": "web.example.com", "root_dir": "", "build_command": None, "start_command": None}
    assert sealed(b, token, "PUT", "/api/cluster/state", {"apps": [app]})[0] == 200
    bad = [{"apps": [{**app, "start_command": "node a\nExecStartPre=/bin/sh -c id"}]},
           {"apps": [{**app, "domain": "x.com;\n}"}]},
           {"apps": [{**app, "aliases": ["a.com\nserver {"]}]},
           {"apps": [{**app, "env": {"A": "1\nB=2"}}]},
           {"apps": [{**app, "root_dir": "../../etc"}]},
           {"apps": [], "users": [{"username": "../root", "password_hash": "x", "role": "admin"}]},
           {"apps": [], "users": [{"username": "eve", "password_hash": "x", "role": "god"}]},
           {"apps": [], "servers": [{"name": "c", "url": "http://203.0.113.4:7070", "token": "masc_x"}]},
           {"apps": [], "letsencrypt_email": "a@b.c\n[github]"},
           {"apps": [], "epoch": 2 ** 40}]
    for state in bad:
        code, answer = sealed(b, token, "PUT", "/api/cluster/state", state)
        assert code == 400 and "invalid state" in answer["detail"], state
    assert b_app.state.cluster.stored_state()["apps"][0]["id"] == "web"  # the good one is kept
    with pytest.raises(ClusterError):
        check_state(bad[0])


def test_a_server_cannot_take_the_address_of_another(pair):
    a, b, ah, bh = pair["a"], pair["b"], pair["ah"], pair["bh"]
    a.put("/api/cluster/self", json={"name": "a", "address": "10.0.0.1"}, headers=ah)
    b.put("/api/cluster/self", json={"name": "b", "address": "10.0.0.2"}, headers=bh)
    token = b.post("/api/cluster/tokens", json={"name": "a"}, headers=bh).json()["token"]
    assert a.post("/api/cluster/servers", json={"url": "https://mas-b.example.com", "token": token},
                  headers=ah).status_code == 200
    b.put("/api/cluster/self", json={"name": "b", "address": "10.0.0.1"}, headers=bh)  # A's own address
    view = a.get("/api/cluster").json()["servers"][0]
    assert "another server" in view["error"] and pair["a_db"].list_cluster_servers()[0]["address"] == "10.0.0.2"
    b.put("/api/cluster/self", json={"name": "b", "address": "10.0.0.5"}, headers=bh)  # it really moved
    assert a.get("/api/cluster").json()["servers"][0]["address"] == "10.0.0.5"


def test_a_hostile_server_cannot_write_into_nginx(tmp_path):
    """Addresses and ports another server answers end up in nginx: anything but host:port is refused."""
    from mas.cluster import peer_address, peer_ports
    from mas.templates import upstream_block

    with pytest.raises(ClusterError):
        peer_address("10.0.0.2;\n}\nserver {")
    with pytest.raises(ClusterError):
        peer_ports(["1;\n}\nserver { listen 8081; }"])
    for bad in ([True], [0], [70000], ["7300"], "7300", list(range(1, 40))):
        with pytest.raises(ClusterError):
            peer_ports(bad)
    assert peer_ports([7300, 7301]) == [7300, 7301]
    with pytest.raises(ValueError):
        upstream_block("web", ["127.0.0.1:7100", "10.0.0.2:1;\n}\nserver { root /; }"])
    assert "server [fd00::2]:7300 " in upstream_block("web", ["127.0.0.1:7100", "[fd00::2]:7300"])

    def evil(method, url, headers, body, timeout):
        return 200, {"name": "b", "address": "10.0.0.2 ;include /etc/shadow"}

    a, a_app, a_db, a_host, ah = mas(tmp_path, "evil", opener=evil)
    r = a.post("/api/cluster/servers", json={"url": "https://mas-b.example.com", "token": "masc_x_long_enough"}, headers=ah)
    assert r.status_code == 400 and not a_db.list_cluster_servers()


def test_peer_redirects_are_refused():
    """urllib would send the join token to wherever a peer redirects: the opener refuses redirects."""
    import http.server
    import threading

    from mas.cluster import _urllib_opener

    seen: list[str] = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append(self.headers.get("Authorization") or "")
            if self.path == "/api/cluster/self":
                self.send_response(302)
                self.send_header("Location", "/stolen")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        status, payload = _urllib_opener("GET", f"http://127.0.0.1:{srv.server_port}/api/cluster/self",
                                         {"Authorization": "Bearer masc_secret"}, None, 5)
    finally:
        srv.shutdown()
    assert status == 302 and "refused" in payload["detail"] and seen == ["Bearer masc_secret"]


def test_sealed_calls_cannot_be_replayed_or_altered(pair):
    b, bh = pair["b"], pair["bh"]
    b.put("/api/cluster/self", json={"name": "b", "address": "10.0.0.2"}, headers=bh)
    token = b.post("/api/cluster/tokens", json={"name": "a"}, headers=bh).json()["token"]
    h = auth_hash(token)
    authorization, _ = clusterseal.seal_request(h, "GET", "/api/cluster/self", "1:a", None)
    first = b.get("/api/cluster/self", headers={"Authorization": authorization, "X-Mas-Primary": "1:a"})
    assert first.status_code == 200 and set(first.json()) == {"sealed", "v"}  # the answer is encrypted too
    assert clusterseal.open_payload(h, first.json(), clusterseal.nonce_of(authorization))["name"] == "b"
    # an older answer sent back for another request (someone on the network) does not open
    other, _ = clusterseal.seal_request(h, "GET", "/api/cluster/self", "1:a", None)
    with pytest.raises(ValueError, match="not the answer"):
        clusterseal.open_payload(h, first.json(), clusterseal.nonce_of(other))
    assert b.get("/api/cluster/self", headers={"Authorization": authorization}).status_code == 401  # replayed
    authorization, _ = clusterseal.seal_request(h, "GET", "/api/cluster/self", "1:a", None)
    assert b.get("/api/cluster/copies", headers={"Authorization": authorization}).status_code == 401  # other path
    authorization, data = clusterseal.seal_request(h, "PUT", "/api/cluster/state", "", {"apps": []})
    tampered = data.replace(b'"sealed": "', b'"sealed": "x')
    assert b.put("/api/cluster/state", headers={"Authorization": authorization}, content=tampered).status_code == 401
    old = clusterseal.seal_request(h, "GET", "/api/cluster/self", "1:a", None)[0].split(".")
    old[1] = str(int(old[1]) - 3600)
    assert b.get("/api/cluster/self", headers={"Authorization": ".".join(old)}).status_code == 401  # stale
    forged = b.get("/api/cluster/self", headers={"x-mas-peer": h})  # only the middleware may set it
    assert forged.status_code == 401
    # the primary's epoch is required, signed, and may not leap ahead (that would lock the real primary out)
    assert sealed(b, token, "GET", "/api/cluster/self", primary="")[0] == 409
    assert sealed(b, token, "GET", "/api/cluster/self", primary="99999:evil")[0] == 409
    assert sealed(b, token, "GET", "/api/cluster/self", primary="3:a")[0] == 200
    assert sealed(b, token, "GET", "/api/cluster/self", primary="1:a")[0] == 409  # older than the latest seen


def test_the_join_token_never_goes_in_clear(tmp_path):
    calls: list[str] = []

    def peer(method, url, headers, body, timeout):
        calls.append(headers["Authorization"].split()[0])
        return 401, {"detail": "invalid cluster token"}  # a Mas before sealed calls, or someone in the middle

    a, a_app, a_db, a_host, ah = mas(tmp_path, "a", opener=peer)
    r = a.post("/api/cluster/servers", json={"url": "https://old.example.com", "token": "masc_" + "t" * 43}, headers=ah)
    assert r.status_code == 400 and "update Mas" in r.json()["detail"]
    assert calls == ["MasSeal"]  # no second try with the token as a bearer


def test_nonces_outlive_a_restart(tmp_path):
    db = Database(tmp_path / "mas.db")
    now = time.time()
    assert clusterseal._Nonces(store=db.seen_before).fresh("n" * 24, now)
    # a new process (empty memory) still refuses a nonce already used: no replay just after a restart
    assert not clusterseal._Nonces(store=db.seen_before).fresh("n" * 24, now)
    assert clusterseal._Nonces(store=db.seen_before).fresh("m" * 24, now)


def test_seen_before_keeps_each_duration(tmp_path):
    db = Database(tmp_path / "mas.db")
    assert not db.seen_before(["long"], 7 * 86400)
    assert not db.seen_before(["short"], -1)  # already expired: forgotten at the next call
    assert not db.seen_before(["short"], 60) and db.seen_before(["long"], 1)


def test_a_server_answering_odd_shapes_breaks_nothing(tmp_path):
    """A server that was taken over answers what it wants: the overview and the failover of the others go on."""
    a, a_app, db, a_host, ah = mas(tmp_path, "a")
    cluster = a_app.state.cluster
    answers = iter([{"memory": "lots", "apps": ["x", {"id": 3}, {"id": "ok"}], "gitlab": "no", "address": 7},
                    {"name": "b\x1b[2J\nfake log line", "secret": "x", "load": ["1", 0.5],
                     "gitlab": [{"name": "gl", "url": "javascript:alert(1)"}, {"url": "https://gitlab.example.com"}]},
                    ["not", "an", "object"]])
    cluster._call = lambda server, method, path, body=None, timeout=15: next(answers)
    info = cluster.self_info({"name": "evil"})
    assert info["memory"] == {} and [a["id"] for a in info["apps"]] == ["ok"] and info["gitlab"] == [] \
        and info["address"] is None
    info = cluster.self_info({"name": "evil"})  # fields it does not know are dropped, texts made printable
    assert info["name"] == "b[2Jfake log line" and "secret" not in info and info["load"] == [0.5]
    assert [g["url"] for g in info["gitlab"]] == [None, "https://gitlab.example.com"]
    with pytest.raises(ClusterError, match="not an object"):
        cluster.self_info({"name": "evil"})


def test_a_huge_answer_from_a_peer_is_refused(monkeypatch):
    from mas import cluster as cluster_mod

    class Resp:
        status = 200

        def read(self, n=-1):
            assert n != -1, "the answer must be read with a limit"
            return b"x" * n

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cluster_mod._OPENER, "open", lambda req, timeout: Resp())
    import pytest
    with pytest.raises(cluster_mod.ClusterError):
        cluster_mod._urllib_opener("GET", "https://peer.example.com/api/x", {}, None, 5)


def test_a_sealed_call_with_an_unknown_key_is_refused_before_its_body_is_read():
    import asyncio
    import time as _time
    from mas.clusterseal import SealMiddleware

    reads, sent = [], []

    async def receive():
        reads.append(1)
        return {"type": "http.request", "body": b"x" * 1024, "more_body": True}

    async def send(message):
        sent.append(message)

    async def inner(scope, receive, send):  # never reached
        raise AssertionError("the route ran")

    mw = SealMiddleware(inner, lookup=lambda kid: None)
    for ts in (int(_time.time()), 1):  # unknown key; a known key but a time far from now
        auth = f"MasSeal {'a' * 16}.{ts}.{'b' * 24}.{'c' * 64}"
        scope = {"type": "http", "path": "/api/cluster/state", "method": "PUT", "query_string": b"",
                 "headers": [(b"authorization", auth.encode())]}
        asyncio.run(mw(scope, receive, send))
        mw.lookup = lambda kid: "0" * 64
    assert reads == [] and [m["status"] for m in sent if m["type"] == "http.response.start"] == [401, 401]


def test_each_server_reports_a_health_summary_without_waiting_for_the_checks(tmp_path):
    """The primary's probe gets the last summary at once; a stale one is refreshed in the background."""
    import threading
    from mas.health import Check
    client, app, db, host, h = mas(tmp_path, "a")
    cluster = app.state.cluster
    gate, calls = threading.Event(), []

    def checks():
        calls.append(1)
        gate.wait(5)
        return [Check("error", "platform", "Disk almost full", "x"), Check("warning", "platform", "No swap", "y"),
                Check("info", "platform", "fine", "z")]

    cluster.run_checks = checks
    assert cluster.info()["health"] is None  # first look: the checks start, the probe does not wait
    assert cluster.info()["health"] is None and len(calls) == 1  # one run at a time
    gate.set()
    for _ in range(100):
        if cluster._health is not None:
            break
        time.sleep(0.02)
    summary = cluster.info()["health"]
    assert summary["errors"] == 1 and summary["warnings"] == 1 and summary["titles"] == ["Disk almost full"]
    assert len(calls) == 1  # fresh: not checked again
    cluster._health["checked_at"] -= cluster.HEALTH_TTL + 1
    assert cluster.info()["health"]["errors"] == 1  # the stale summary is still shown while it is refreshed
    for _ in range(100):
        if len(calls) == 2 and not cluster._health_lock.locked():
            break
        time.sleep(0.02)
    assert len(calls) == 2
    assert client.get("/api/cluster").json()["self"]["health"]["errors"] == 1


def test_the_primary_applies_only_safe_fixes_on_another_server(tmp_path, monkeypatch):
    """Signed by the primary, checked again there: a dangerous fix stays with a person at that server."""
    from mas.agent import create_agent_app
    from mas.cluster import remote_fix_allowed
    from mas.health import Check
    from mas.healthfix import HealthFixer
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    app = create_agent_app(host, Config(secret_key_path="/etc/mas/secret.key", cluster_role="agent",
                                        cluster_address="10.0.0.7"), db)
    client = TestClient(app)
    token = app.state.cluster.create_token("primary")
    applied = []
    monkeypatch.setattr(HealthFixer, "apply", lambda self, action, target: applied.append((action, target))
                        or {"ok": True, "output": "swap of 2 GB created"})
    assert remote_fix_allowed("swap-create") and not remote_fix_allowed("cert-delete")
    for action in ("cert-delete", "ssh-root-keys-only", "disk-cleanup", "firewall-open-ports", "nope"):
        code, body = sealed(client, token, "POST", "/api/cluster/fix", {"action": action, "target": "x"})
        assert code == 400 and "own dashboard" in body["detail"], (action, body)
    assert applied == []
    assert client.post("/api/cluster/fix", json={"action": "swap-create", "target": "swap"}).status_code == 401
    code, body = sealed(client, token, "POST", "/api/cluster/fix", {"action": "swap-create", "target": "swap"})
    assert code == 200 and body == {"ok": True, "output": "swap of 2 GB created"}
    assert applied == [("swap-create", "swap")]
    with db.tx() as c:
        rows = c.execute("SELECT actor, action, ok FROM audit_log WHERE action = 'fix-swap-create'").fetchall()
    assert [(r[1], r[2]) for r in rows] == [("fix-swap-create", 1)] and rows[0][0] == "primary server a"

    # the summary offers only the safe fixes, and the primary keeps only those from what a server sends
    cluster = app.state.cluster
    cluster.run_checks = lambda: [Check("warning", "memory", "No swap", "x", action="swap-create", target="swap"),
                                  Check("error", "certificates", "Unused certificate", "y", action="cert-delete",
                                        target="old.example.com")]
    cluster._health_lock.acquire()
    cluster._refresh_health()
    fixes = cluster.info()["health"]["fixes"]
    assert [f["action"] for f in fixes] == ["swap-create"] and fixes[0]["label"]


def test_a_peer_summary_is_filtered_by_the_primary(tmp_path):
    from mas.cluster import Cluster
    client, app, db, host, h = mas(tmp_path, "a")
    cluster: Cluster = app.state.cluster
    answer = {"name": "b", "version": "1", "address": "10.0.0.8", "load": [0.1], "apps": [], "health": {
        "checked_at": 1, "errors": 2, "warnings": 1, "titles": ["Disk full\u202e", 7, "x" * 500],
        "fixes": [{"title": "No swap", "action": "swap-create", "target": "swap", "label": "Create a swap file"},
                  {"title": "Cert", "action": "cert-delete", "target": "a.example.com", "label": "Delete"},
                  {"title": "Bad", "action": 3, "target": "x"}]}}
    cluster._call = lambda server, method, path, body=None, timeout=15: answer
    info = cluster.self_info({"name": "b", "url": "http://10.0.0.8:7070"})
    assert info["health"]["errors"] == 2 and info["health"]["titles"][0] == "Disk full"
    assert len(info["health"]["titles"]) == 2 and len(info["health"]["titles"][1]) == 200
    assert [f["action"] for f in info["health"]["fixes"]] == ["swap-create"]
    answer.pop("health")
    assert "health" not in cluster.self_info({"name": "b", "url": "http://10.0.0.8:7070"})  # an older Mas


def test_remote_fixes_are_for_administrators_in_the_dashboard(tmp_path):
    client, app, db, host, h = mas(tmp_path, "a")
    uid = db.get_user("admin")["id"] if hasattr(db, "get_user") else 1
    token = auth.new_api_token()
    db.create_api_token("w", auth.hash_token(token), uid, "write", None)
    body = {"action": "swap-create", "target": "swap"}
    r = TestClient(app).post("/api/cluster/servers/1/fix", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403
    db.create_user("viewer", auth.hash_password(PASSWORD), role="viewer")
    viewer = TestClient(app)
    csrf = viewer.post("/api/login", json={"username": "viewer", "password": PASSWORD}).json()["csrf"]
    assert viewer.post("/api/cluster/servers/1/fix", json=body, headers={"X-CSRF-Token": csrf}).status_code == 403
    r = client.post("/api/cluster/servers/1/fix", json=body, headers=h)
    assert r.status_code == 400 and r.json()["detail"] == "unknown server"
    r = client.post("/api/cluster/servers/1/fix", json={**body, "action": "cert-delete"}, headers=h)
    assert r.status_code == 400
