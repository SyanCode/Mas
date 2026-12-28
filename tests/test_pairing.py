"""Servers of a network finding each other (mas.lan) and joining with a code to compare (mas.pairing)."""

from __future__ import annotations

import asyncio
import json
import socket
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_cluster import FakeGitHub, mas

from mas import auth, lan, pairing
from mas.cluster import ClusterError, hash_token
from mas.host import CommandResult

A, B = "192.168.1.10", "192.168.1.20"


def addresses(host, address: str, extra: str = "") -> None:
    """The fixture's `ip addr`: a LAN card and Docker's bridge."""
    before = host.run
    text = ("1: lo    inet 127.0.0.1/8 scope host lo\n"
            f"2: eth0    inet {address}/24 brd 192.168.1.255 scope global eth0\n"
            "3: docker0    inet 172.17.0.1/16 scope global docker0\n" + extra)
    host.run = lambda argv, timeout=None: CommandResult(0, text, "") if argv[:1] == ["ip"] else before(argv, timeout)


@pytest.fixture
def two(tmp_path):
    b, b_app, b_db, b_host, bh = mas(tmp_path, "b")
    b_app.state.deployer._start_worker = lambda: None
    door = TestClient(lan.LanDoor(b_app), client=(A, 40000), base_url=f"http://{B}:7070")
    wire: list[str] = []

    def to_b(method, url, headers, body, timeout):
        assert url.startswith(f"http://{B}:7070/")
        r = door.request(method, url, headers=headers, content=body)
        wire.append((body or b"").decode() + r.text)
        return r.status_code, r.json()

    a, a_app, a_db, a_host, ah = mas(tmp_path, "a", opener=to_b)
    a_app.state.deployer.github = lambda: FakeGitHub()
    a_app.state.deployer._start_worker = lambda: None
    a_app.state.pairing.poll_every = 0.02
    addresses(a_host, A)
    addresses(b_host, B)
    a_app.state.cluster.configure("web-1", A)
    b_app.state.cluster.configure("web-2", None)
    return {"a": a, "a_app": a_app, "a_db": a_db, "ah": ah, "b": b, "b_app": b_app, "b_db": b_db, "bh": bh,
            "door": door, "wire": wire}


def wait_for(client, join_id, *states):
    for _ in range(300):
        got = client.get(f"/api/cluster/joins/{join_id}").json()
        if got["state"] in states:
            return got
        time.sleep(0.02)
    raise AssertionError(got)


def test_a_server_joins_with_a_code_and_a_click(two):
    a, b, ah, bh = two["a"], two["b"], two["ah"], two["bh"]
    two["a_db"].create_app("web", name="web", repo="acme/web", branch="main", type="nextjs", port=7100, mode="managed",
                           installation_id=7, domain="web.example.com")
    two["a_db"].create_app("bot", name="bot", repo="acme/bot", branch="main", type="node", port=7101, mode="managed")
    host = two["a_app"].state.cluster.host
    for app_id in ("web", "bot"):
        host.write_text(f"/srv/mas/apps/{app_id}/releases/r1/package.json", "{}")
        host.symlink_atomic(f"/srv/mas/apps/{app_id}/releases/r1", f"/srv/mas/apps/{app_id}/current")
    bot = two["a_db"].create_release("bot", "manual", "admin", "b" * 40)
    two["a_db"].update_release(bot, status="live")
    two["a_db"].update_app("bot", current_release=bot)
    rid = two["a_db"].create_release("web", "manual", "admin", "a" * 40)
    two["a_db"].update_release(rid, status="live")
    two["a_db"].update_app("web", current_release=rid)
    join = a.post("/api/cluster/joins", json={"address": B, "spread": True, "takeover": False}, headers=ah).json()
    assert join["name"] == "web-2" and join["state"] == "waiting" and len(join["code"]) == 6
    asked = b.get("/api/cluster/discovery").json()["requests"]
    assert [(r["name"], r["address"], r["code"]) for r in asked] == [("web-1", A, join["code"])]
    assert two["b_db"].list_cluster_tokens() == []  # nothing before a person accepts
    assert b.post(f"/api/cluster/requests/{asked[0]['id']}/accept", headers=bh).status_code == 200
    done = wait_for(a, join["id"], "joined", "failed")
    assert done["state"] == "joined", done
    server = two["a_db"].list_cluster_servers()[0]
    assert server["address"] == B and two["b_app"].state.cluster.address() == B  # set by itself
    assert json.loads(two["a_db"].get_app("web")["cluster"]) == [server["id"]]
    assert not two["a_db"].get_app("bot")["cluster"]  # no domain: a second copy would answer twice
    assert two["a_app"].state.cluster.is_standby(server["id"]) is False  # not asked for: no secret sent
    assert two["b_app"].state.cluster.driven_by() == "web-1"
    assert "masc_" not in "".join(two["wire"])  # the token never crossed the network in clear
    row = two["b_db"].list_pairings()[0]
    assert row["secret"] == "" and "masc_" not in json.dumps(row)
    # once used, the request opens nothing more
    assert b.post(f"/api/cluster/requests/{asked[0]['id']}/accept", headers=bh).status_code == 400
    assert len(two["b_db"].list_cluster_tokens()) == 1
    assert a.post("/api/cluster/joins", json={"address": B}, headers=ah).status_code == 400  # already there


def test_a_refused_request_gives_nothing(two):
    join = two["a"].post("/api/cluster/joins", json={"address": B}, headers=two["ah"]).json()
    rid = two["b"].get("/api/cluster/discovery").json()["requests"][0]["id"]
    assert two["b"].delete(f"/api/cluster/requests/{rid}", headers=two["bh"]).status_code == 200
    assert wait_for(two["a"], join["id"], "refused")
    assert two["b_db"].list_cluster_tokens() == [] and two["a_db"].list_cluster_servers() == []


def test_someone_in_between_changes_the_code(two):
    """A relay has to commit to its keys first: the two screens cannot show the same code."""
    b_side = two["b_app"].state.pairing
    _, evil = pairing._new_key()
    opened = b_side.open("web-1", pairing.commitment(evil, "0" * 64), A, B)
    _, honest = pairing._new_key()
    # what it promised is not what it reveals: refused, and the request is gone
    with pytest.raises(ClusterError, match="altered"):
        b_side.reveal(opened["id"], honest, "0" * 64)
    assert b_side.requests() == []
    opened = b_side.open("web-1", pairing.commitment(evil, "0" * 64), A, B)
    b_side.reveal(opened["id"], evil, "0" * 64)
    assert b_side.requests()[0]["code"] == pairing.code_of(evil, opened["pub"], "0" * 64)
    assert pairing.code_of(evil, opened["pub"], "0" * 64) != pairing.code_of(honest, evil, "1" * 64)


def test_requests_are_few_short_lived_and_can_be_turned_off(two, monkeypatch):
    side = two["b_app"].state.pairing
    for n in range(pairing.MAX_WAITING):
        side.open("x", "0" * 64, f"192.168.1.{100 + n}", B)
    with pytest.raises(ClusterError, match="too many"):
        side.open("x", "0" * 64, "192.168.1.200", B)
    side.open("again", "1" * 64, "192.168.1.100", B)  # the same address replaces its own request
    assert len(two["b_db"].list_pairings()) == pairing.MAX_WAITING
    later = time.time() + pairing.TTL + 1
    monkeypatch.setattr(pairing.time, "time", lambda: later)
    assert side.requests() == [] and two["b_db"].list_pairings() == []
    side.cluster.config.cluster_discoverable = False
    with pytest.raises(ClusterError):
        side.open("x", "0" * 64, A, B)


def test_a_server_that_drives_others_is_not_driven(two):
    two["b_db"].add_cluster_server("c", "http://192.168.1.30:7070", "x", "192.168.1.30")
    two["a"].post("/api/cluster/joins", json={"address": B}, headers=two["ah"])
    rid = two["b"].get("/api/cluster/discovery").json()["requests"][0]["id"]
    r = two["b"].post(f"/api/cluster/requests/{rid}/accept", headers=two["bh"])
    assert r.status_code == 400 and "already drives" in r.json()["detail"]


def test_the_private_door_opens_on_servers_calls_only(two):
    door, b = two["door"], two["b"]
    for method, path in (("GET", "/"), ("GET", "/api/health"), ("POST", "/api/login"), ("GET", "/api/cluster"),
                         ("GET", "/api/cluster/self"), ("POST", "/api/cluster/tokens"), ("GET", "/api/cluster/discovery"),
                         ("GET", "/api/cluster/pair/../../users"), ("POST", "/mcp")):
        assert door.request(method, path).status_code == 404, path
    door.cookies.update(dict(b.cookies))  # a session of the dashboard is worth nothing here
    assert door.get("/api/cluster").status_code == 404
    # and the other way round: the internet, through nginx, cannot send a request
    r = b.post("/api/cluster/pair", json={"name": "x", "commit": "0" * 64})
    assert r.status_code == 404 and two["b_db"].list_pairings() == []
    public = TestClient(lan.LanDoor(two["b_app"]), client=("203.0.113.5", 4000))
    assert public.post("/api/cluster/pair", json={"name": "x", "commit": "0" * 64}).status_code == 404


def test_an_agent_can_be_asked_too(tmp_path):
    from mas.agent import create_agent_app
    from mas.config import Config
    from mas.db import Database
    import server
    from mas.host import FixtureHost
    host = FixtureHost(server.build(tmp_path / "srv"))
    app = create_agent_app(host, Config(cluster_role="agent", cluster_address=B), Database(tmp_path / "x.db"))
    near = TestClient(app, client=(A, 1))
    assert near.post("/api/cluster/pair", json={"name": "a", "commit": "0" * 64}).status_code == 200
    far = TestClient(app, client=("203.0.113.5", 1))
    assert far.post("/api/cluster/pair", json={"name": "a", "commit": "0" * 64}).status_code == 404


def test_tokens_and_viewers_never_reach_the_new_routes():
    for path in ("discovery", "joins", "joins/x", "requests/x/accept", "pair", "takeover", "handover", "vip",
                 "maintenance/plan", "maintenance/start", "maintenance/end", "min-servers"):
        assert not auth.api_token_allowed(f"/api/cluster/{path}"), path


# -- finding each other ---------------------------------------------------------------------------------------


def test_interfaces_leave_containers_and_public_addresses_out(two):
    host = two["b_app"].state.host
    addresses(host, B, "4: eth1    inet 203.0.113.9/24 scope global eth1\n5: wg0    inet 10.8.0.2/24 scope global wg0\n")
    assert [i["address"] for i in lan.interfaces(host)] == [B, "10.8.0.2"]
    assert lan.door_addresses(two["b_app"].state.cluster) == [B, "10.8.0.2"]
    two["b_app"].state.cluster.config.cluster_discoverable = False
    assert lan.door_addresses(two["b_app"].state.cluster) == []


def test_the_question_and_its_answer_over_udp(two):
    """Real sockets, on the loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    beacon = lan.Beacon(two["b_app"].state.cluster, port=port, bind="127.0.0.1")
    assert beacon.start()
    try:
        found = lan.ask(["127.0.0.1"], timeout=0.6, port=port)
        assert [(f["name"], f["address"], f["port"], f["driven"]) for f in found] == [("web-2", "127.0.0.1", 7070, False)]
    finally:
        beacon.stop()
    cluster = two["b_app"].state.cluster
    asked = lan.question("0" * 16)
    assert len(lan.answer(cluster, asked)) <= len(asked)  # nothing to amplify
    for bad in (b"", b"{}", asked.strip(), b"[" * 600, b"x" * 600, lan.question("zz")):
        assert lan.answer(cluster, bad) is None


def test_the_finder_proposes_only_servers_outside_the_cluster(two):
    cluster = two["a_app"].state.cluster
    asked = []

    def asker(targets):
        asked.append(targets)
        base = {"port": 7070, "driven": False, "former": False, "found": True, "heard": None}
        return [{**base, "id": "1" * 16, "address": B, "name": "web-2"},
                {**base, "id": "2" * 16, "address": "192.168.1.30", "name": "web-3", "driven": True},
                {**base, "id": lan.instance_id(cluster.db), "address": A, "name": "web-1"}]
    finder = lan.Finder(cluster, asker)
    assert [s["name"] for s in finder.look()] == ["web-2", "web-3"]  # not itself
    assert "192.168.1.255" in asked[0] and A not in asked[0] and not any(t.startswith("172.17.") for t in asked[0])
    finder.look(deep=True)
    assert len(asked[1]) >= 250
    cluster.db.add_cluster_server("web-2", f"http://{B}:7070", "x", B)
    assert [s["name"] for s in finder.available()] == ["web-3"]


def test_the_private_door_really_listens(two, monkeypatch):
    """The second uvicorn server, on a loopback address standing for the private one."""
    monkeypatch.setattr(lan, "door_addresses", lambda cluster: ["127.0.0.1"])
    monkeypatch.setattr(lan, "is_private", lambda address: True)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    inner = FastAPI()

    @inner.get("/api/cluster/pair/" + "a" * 32)
    def ok():
        return {"ok": True}

    async def go():
        import urllib.request
        task = asyncio.create_task(lan.serve_door(inner, two["b_app"].state.cluster, port))
        try:
            for _ in range(100):
                await asyncio.sleep(0.05)
                try:
                    return await asyncio.to_thread(lambda: json.load(urllib.request.build_opener(
                        urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{port}/api/cluster/pair/{'a' * 32}")))
                except OSError:
                    continue
        finally:
            task.cancel()
            await asyncio.sleep(0.3)
    assert asyncio.run(go()) == {"ok": True}


# -- a server that falls, and comes back ----------------------------------------------------------------------


def test_with_two_servers_the_copy_comes_back_when_the_server_does(two):
    cluster, db = two["a_app"].state.cluster, two["a_db"]
    token = two["b_app"].state.cluster.create_token("web-1")
    two["b_app"].state.cluster.configure(None, B)
    sid = cluster.add_server(f"http://{B}:7070", token)["id"]
    db.create_app("web", name="web", repo="acme/web", branch="main", type="nextjs", port=7100, mode="managed",
                  installation_id=7, cluster=json.dumps([sid]))
    rid = db.create_release("web", "manual", "admin", "a" * 40)
    db.update_app("web", current_release=rid)
    answer = cluster.opener

    def dead(*args):
        raise OSError("timed out")
    cluster.opener = dead
    cluster.watch(now=1000)
    cluster.watch(now=1121)
    assert db.get_app("web")["cluster"] is None  # served by this one alone
    cluster.opener = answer
    assert any("back on web-2" in n for n in cluster.watch(now=1300))
    assert json.loads(db.get_app("web")["cluster"]) == [sid]
    assert db.list_releases("web", 1)[0]["sha"] == "a" * 40  # the live version, not a newer commit
    # in maintenance, silence is expected: nothing moves
    db.set_setting("cluster_maintenance", json.dumps({str(sid): {"since": 1, "by": "admin"}}))
    cluster.opener = dead
    cluster.watch(now=2000)
    cluster.watch(now=2200)
    assert json.loads(db.get_app("web")["cluster"]) == [sid]


def test_a_replaced_main_server_steps_aside_and_can_come_back(two):
    a, b = two["a_app"].state.cluster, two["b_app"].state.cluster
    db = two["a_db"]
    b.configure(None, B)
    token = b.create_token("web-1")
    sid = a.add_server(f"http://{B}:7070", token)["id"]
    db.create_app("web", name="web", repo="acme/web", branch="main", type="nextjs", port=7100, mode="managed",
                  installation_id=7, domain="web.example.com", cluster=json.dumps([sid]))
    db.create_app("shop", name="shop", repo="acme/shop", branch="main", type="node", port=7101, mode="managed",
                  installation_id=7)
    from mas.envcrypt import encrypt_env
    db.update_app("shop", env=encrypt_env(a._fernet(), {"DATABASE_URL": "postgresql://u:p@127.0.0.1:5432/shop"}))
    assert a.local_data(db.get_app("shop")) == ["variable DATABASE_URL"]
    a.set_auto_takeover(True)
    a.watch()
    assert b.stored_state()["takeover"] == {"auto": True, "rank": 0}
    done = b.promote(force=True, auto=True)
    assert done["apps"] == ["web"] and done["held"] == ["shop"]  # its database is on web-1: not started empty
    assert two["b_db"].get_app("shop") is None and b.stored_state() is None
    # web-1 comes back, believes it is still the main one, and learns otherwise from a sealed answer
    a.watch()
    assert a.superseded()["by"] == "web-2" and a.watch() == []
    # it may be added back from web-2, and its own copy of the app becomes a copy
    a.create_token("web-2")
    copy = a.put_copy("web", {"leader": "web-2", "sha": "a" * 40, "git_token": "t" * 20,
                              "spec": {"name": "web", "repo": "acme/web", "branch": "main", "type": "nextjs"}})
    assert copy["ports"] == [7100]
    app = db.get_app("web")
    assert app["replica_of"] == "web-2" and app["domain"] is None and app["bind"] == A
    assert db.get_app("shop")["replica_of"] is None
    assert hash_token(token) in json.loads(two["b_db"].get_setting("cluster_former_tokens"))


def test_handing_the_lead_over_and_back(tmp_path):
    """A maintenance of the main server: web-2 leads, then gives the role back. Every call between them is real."""
    apps, clients = {}, {}

    def route(source):
        def call(method, url, headers, body, timeout):
            address, path = url.split("//")[1].split(":7070", 1)
            r = TestClient(lan.LanDoor(apps[address]), client=(source, 4000)).request(method, path, headers=headers,
                                                                                    content=body)
            return r.status_code, r.json()
        return call
    for name, address in (("web-1", A), ("web-2", B)):
        client, app, _, host, h = mas(tmp_path, name, opener=route(address))
        app.state.deployer.github = lambda: FakeGitHub()
        app.state.deployer._start_worker = lambda: None
        addresses(host, address)
        app.state.cluster.configure(name, address)
        app.state.takeover.restart = lambda: None
        app.state.takeover.find_router = lambda: (_ for _ in ()).throw(__import__("mas.router").router.RouterError("no"))
        apps[address], clients[address] = app, (client, h)
    one, two_ = apps[A].state.cluster, apps[B].state.cluster
    sid = one.add_server(f"http://{B}:7070", two_.create_token("web-1"))["id"]
    one.db.create_app("web", name="web", repo="acme/web", branch="main", type="nextjs", port=7100, mode="managed",
                      installation_id=7, domain="web.example.com", cluster=json.dumps([sid]))
    rid = one.db.create_release("web", "manual", "admin", "a" * 40)
    one.db.update_app("web", current_release=rid)
    one.watch()
    client, h = clients[A]
    r = client.post("/api/cluster/maintenance/start", json={"servers": [0], "force": True}, headers=h)
    assert r.status_code == 200 and r.json()["handed_to"] == "web-2", r.text
    assert one.superseded()["by"] == "web-2" and one.db.list_cluster_servers() == []
    back = two_.db.list_cluster_servers()
    assert [s["address"] for s in back] == [A] and back[0]["id"] in two_.in_maintenance()
    assert json.loads(two_.db.get_app("web")["cluster"]) == [back[0]["id"]]
    # end of the maintenance on web-2, then the role goes back
    client2, h2 = clients[B]
    r = client2.post("/api/cluster/maintenance/end", json={"server": back[0]["id"]}, headers=h2)
    assert r.status_code == 200 and two_.in_maintenance() == {}, r.text
    two_.watch()
    r = client2.post("/api/cluster/handover", json={"server": back[0]["id"]}, headers=h2)
    assert r.status_code == 200, r.text
    assert one.superseded() is None and two_.superseded()["by"] == "web-1"
    web = one.db.get_app("web")
    assert web["replica_of"] is None and web["domain"] == "web.example.com" and one.epoch() == 3
    assert [s["address"] for s in one.db.list_cluster_servers()] == [B]
