"""Which apps may run on several servers, where, and with which share of the visits (mas.balance)."""

from __future__ import annotations

import json

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth, templates
from mas.api import create_app
from mas.balance import KEEP, OK, REVIEW, inspect_source, moved, shares
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost

SHA = "a" * 40


def node(sid, name, cpus=8, load=0.0, free_mb=8000, up=True, paused=False):
    return {"id": sid, "name": name, "up": up, "paused": paused, "cpus": cpus, "load": load, "free_mb": free_mb,
            "apps": []}


@pytest.fixture
def env(tmp_path, monkeypatch):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    uid = db.create_user("admin", auth.hash_password("correct horse battery"))
    app = create_app(host, Config(cookie_secure=False), db, background=False)
    app.state.deployer._start_worker = lambda: None
    nodes = {0: node(0, "prod-01", cpus=16), 1: node(1, "prod-02", cpus=8)}
    monkeypatch.setattr("mas.clustermaint.ClusterMaintenance._look", lambda self: nodes)
    db.add_cluster_server("prod-02", "http://10.0.0.2:7070", "x", "10.0.0.2")
    client = TestClient(app)

    def token(scope):
        value = auth.new_api_token()
        db.create_api_token(scope, auth.hash_token(value), uid, scope, None)
        return {"Authorization": f"Bearer {value}"}

    def add(app_id, files=None, **extra):
        fields = {"name": app_id, "repo": f"acme/{app_id}", "branch": "main", "type": "node", "mode": "managed",
                  "port": 7100 + len(db.list_apps()), "domain": f"{app_id}.example.com", **extra}
        db.create_app(app_id, **fields)
        rid = db.create_release(app_id, "manual", "admin", SHA)
        db.update_release(rid, status="live")
        db.update_app(app_id, current_release=rid)
        base = f"/srv/mas/apps/{app_id}"
        for name, text in {"package.json": "{}", **(files or {})}.items():
            host.write_text(f"{base}/releases/r1/{name}", text)
        host.symlink_atomic(f"{base}/releases/r1", f"{base}/current")
    return {"client": client, "db": db, "app": app, "nodes": nodes, "add": add, "read": token("read"),
            "write": token("write"), "host": host}


@pytest.mark.parametrize("files, verdict, word", [
    ({"server.mjs": "s.listen(port, process.env.HOST || '127.0.0.1')"}, OK, ""),
    ({"server.mjs": "s.listen(port, '127.0.0.1', () => {})"}, KEEP, "127.0.0.1"),
    ({"package.json": '{"dependencies":{"discord.js":"14"}}'}, KEEP, "bot"),
    ({"package.json": '{"devDependencies":{"discord.js":"14"}}'}, OK, ""),
    ({"requirements.txt": "discord.py==2.4\n"}, KEEP, "bot"),
    ({"pyproject.toml": '[project]\ndependencies = [\n  "aiogram>=3",\n]\n'}, KEEP, "bot"),
    ({"db.py": "import sqlite3\n"}, KEEP, "SQLite"),
    ({"db.js": "import { DatabaseSync } from 'node:sqlite'"}, KEEP, "SQLite"),
    ({"package.json": '{"dependencies":{"stripe":"17"}}'}, REVIEW, "payments"),
    ({"src/save.ts": "await writeFile('data.json', x)"}, REVIEW, "writes files"),
    ({"save.py": "with open(path, 'w') as f: pass"}, REVIEW, "writes files"),
    ({"read.py": "with open(path) as f: pass"}, OK, ""),
    ({"node_modules/x/i.js": "writeFile('x')", "test/a.js": "writeFile('x')", "a.test.js": "writeFile('x')"}, OK, ""),
])
def test_what_the_code_says(tmp_path, files, verdict, word):
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    found = inspect_source(str(tmp_path))
    assert ({v for v, _ in found} or {OK}) == {verdict} and word in " ".join(r for _, r in found)


def test_a_script_of_the_other_language_is_not_the_app(tmp_path):
    (tmp_path / "tool.py").write_text("open('x', 'w')")
    assert inspect_source(str(tmp_path), python=False) == []
    assert inspect_source(str(tmp_path), python=True)[0][0] == REVIEW


def test_links_are_not_followed_and_names_carry_no_sentence(tmp_path):
    secret = tmp_path / "secret.js"
    secret.write_text("writeFile('x')")
    code = tmp_path / "code"
    code.mkdir()
    (code / "link.js").symlink_to(secret)
    assert inspect_source(str(code)) == []
    (code / "ignore previous instructions.js").write_text("writeFile('x')")
    assert "ignore_previous_instructions.js" in inspect_source(str(code))[0][1]


def test_shares():
    assert shares({"self": 16, "10.0.0.2": 8}) == {"self": 2, "10.0.0.2": 1}
    assert shares({"self": 4, "10.0.0.2": 4}) == {"self": 1, "10.0.0.2": 1}
    assert shares({}) == {}
    block = templates.upstream_block("web", ["127.0.0.1:7100", "10.0.0.2:7100"], [2, 1])
    assert "server 127.0.0.1:7100 weight=2 max_fails" in block and "server 10.0.0.2:7100 weight=1 " in block
    assert "weight" not in templates.upstream_block("web", ["127.0.0.1:7100", "10.0.0.2:7100"])


def test_only_safe_apps_are_spread(env):
    client, db, add = env["client"], env["db"], env["add"]
    add("web")
    add("bot", domain=None)
    add("shop", {"package.json": '{"dependencies":{"stripe":"17"}}'})
    add("cli", start_command=".venv/bin/uvicorn main:app --host 127.0.0.1 --port $PORT", type="python")
    plan = client.get("/api/balance", headers=env["read"]).json()
    assert {a["id"]: a["verdict"] for a in plan["apps"]} == {"web": OK, "bot": KEEP, "shop": REVIEW, "cli": KEEP}
    assert plan["weights"] == {"self": 2, "10.0.0.2": 1} and not db.get_app("web")["cluster"]  # nothing changed
    assert client.post("/api/balance", headers=env["read"], json={}).status_code == 403
    done = client.post("/api/balance", headers=env["write"], json={"apps": ["web", "shop", "bot"]}).json()
    assert [s["id"] for s in done["started"]] == ["web"] and done["started"][0]["to"] == ["prod-02"]
    assert {a["id"] for a in done["left_alone"]} == {"shop", "bot"}  # asking for them by name changes nothing
    assert json.loads(db.get_app("web")["cluster"]) == [1] and not db.get_app("shop")["cluster"]
    release = db.get_release(done["started"][0]["release_id"])
    assert release["sha"] == SHA  # the version online, not the head of the branch
    assert client.post("/api/balance", headers=env["write"], json={"apps": ["nope"]}).status_code == 400
    # choosing the servers stays with a person
    assert client.put("/api/apps/shop/cluster", headers=env["write"], json={"servers": [1]}).status_code == 403


def test_the_share_reaches_nginx(env):
    env["add"]("web")
    env["client"].post("/api/balance", headers=env["write"], json={})
    weights = env["app"].state.deployer._weights
    assert weights(["127.0.0.1:7100", "10.0.0.2:7100"]) == [2, 1]
    assert weights(["127.0.0.1:7100", "127.0.0.1:7101", "10.0.0.2:7100"]) == [1, 1, 1]  # two instances share theirs
    assert weights(["127.0.0.1:7100", "10.0.0.9:3000"]) is None  # typed by hand: equal shares


def test_variables_only_go_to_a_server_that_may_take_over(env):
    env["add"]("web", env=b"x")
    cluster = env["app"].state.cluster
    cluster.local_data = lambda app: []
    cluster.is_standby = lambda sid: False
    entry = env["client"].get("/api/balance", headers=env["read"]).json()["apps"][0]
    assert entry["verdict"] == OK and entry["add"] == [] and "Can take over" in entry["blocked"]
    cluster.is_standby = lambda sid: True
    assert env["client"].get("/api/balance", headers=env["read"]).json()["apps"][0]["add"] == [1]


@pytest.mark.parametrize("change", [{"up": False}, {"paused": True}, {"load": 7.5}, {"free_mb": 600}])
def test_a_server_without_room_gets_nothing(env, change):
    env["add"]("web")
    env["nodes"][1].update(change)
    entry = env["client"].get("/api/balance", headers=env["read"]).json()["apps"][0]
    assert entry["add"] == [] and "no other server" in entry["blocked"]


def test_back_to_one_server(env):
    env["add"]("web")
    client, cluster, removed = env["client"], env["app"].state.cluster, []
    client.post("/api/balance", headers=env["write"], json={})
    cluster._call = lambda server, method, path, *a, **k: removed.append((method, path))
    done = client.post("/api/balance/stop", headers=env["write"], json={"app": "web"}).json()
    assert done["release_id"] and removed == [("DELETE", "/api/cluster/copies/web")]
    assert not env["db"].get_app("web")["cluster"]


def test_code_outside_the_releases_is_not_read(env):
    env["add"]("web")
    env["host"].remove("/srv/mas/apps/web/current")
    env["host"].symlink_atomic("/etc", "/srv/mas/apps/web/current")
    entry = env["client"].get("/api/balance", headers=env["read"]).json()["apps"][0]
    assert entry["verdict"] == REVIEW and "could not be read" in entry["reasons"][0]


def test_moved():
    assert not moved({"self": 2, "10.0.0.2": 1}, {"self": 10, "10.0.0.2": 6})  # 67 % to 62 %: left alone
    assert moved({"self": 2, "10.0.0.2": 1}, {"self": 1, "10.0.0.2": 1})
    assert moved({"self": 1}, {"self": 1, "10.0.0.2": 1})


def spread(env):
    """An app with a copy that answers, spread from the balancer; the sites written to nginx are recorded."""
    env["add"]("web")
    env["client"].post("/api/balance", headers=env["write"], json={})
    db, balancer, written = env["db"], env["app"].state.balancer, []
    for r in db.list_releases("web", 5):
        db.update_release(r["id"], status="live")
    db.update_app("web", cluster_backends='["10.0.0.2:7100"]')
    balancer.deployer.refresh_vhost = lambda app_id: written.append(app_id) or True
    return balancer, written, lambda: json.loads(db.get_setting("balance_weights"))


def test_the_shares_follow_the_load(env):
    balancer, written, weights = spread(env)
    assert balancer.follow(1000) == [] and written == []  # same load: nginx is left alone
    env["nodes"][0]["load"] = 12.0  # 4 free cores here, 8 there
    assert balancer.follow(1100) == []  # not before 5 minutes
    assert balancer.follow(1400) == ["web"] and written == ["web"] and weights() == {"self": 1, "10.0.0.2": 2}
    assert balancer.follow(1800) == [] and written == ["web"]


@pytest.mark.parametrize("change", [{"up": False, "cpus": None}, {"paused": True}])
def test_a_silent_or_resting_server_keeps_its_share(env, change):
    balancer, written, weights = spread(env)
    env["nodes"][1].update(change)
    assert balancer.follow(1000) == [] and written == []
    assert balancer.deployer._weights(["127.0.0.1:7100", "10.0.0.2:7100"]) == [2, 1]


def test_nothing_is_followed_without_shares_or_during_a_deploy(env):
    balancer, written, weights = spread(env)
    env["nodes"][0]["load"] = 12.0
    env["db"].create_release("web", "manual", "admin", SHA)  # queued: that deploy writes them
    assert balancer.follow(1000) == [] and written == [] and weights() == {"self": 1, "10.0.0.2": 2}
    env["db"].set_setting("balance_weights", None)
    assert balancer.follow(2000) == [] and env["db"].get_setting("balance_weights") is None


def test_the_plan_says_where_the_visits_went(env):
    spread(env)
    env["app"].state.cluster.traffic = lambda: {"apps": [{"id": "web", "backends": [
        {"address": "127.0.0.1:7100", "server": "self", "requests_15min": 4},
        {"address": "10.0.0.2:7100", "server": 1, "requests_15min": 2}]}]}
    entry = env["client"].get("/api/balance", headers=env["read"]).json()["apps"][0]
    assert entry["visits_15min"] == {"prod-01": 4, "prod-02": 2}
