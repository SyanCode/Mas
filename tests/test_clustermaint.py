"""Maintenance of cluster servers: the order they stop in, the traffic moved away and back."""

from __future__ import annotations

import json

import pytest

from mas.cluster import ClusterError
from mas.clustermaint import ClusterMaintenance
from mas.db import Database

SHA, NEW = "a" * 40, "b" * 40


class FakeDeployer:
    def __init__(self):
        self.refreshed, self.queued, self.broken = [], [], set()

    def refresh_vhost(self, app_id):
        if app_id in self.broken:
            self.broken.discard(app_id)  # the undo goes through
            raise RuntimeError("nginx -t failed")
        self.refreshed.append(app_id)
        return True

    def enqueue(self, app_id, trigger, actor, sha=None):
        self.queued.append((app_id, trigger, sha))
        return 1


class FakeCluster:
    def __init__(self, db):
        self.db, self.deployer, self.state_sent = db, FakeDeployer(), {}
        self.infos, self.down, self.standby, self.data = {0: node()}, set(), set(), set()

    def name(self):
        return "main"

    def info(self):
        return self.infos[0]

    def self_info(self, server, timeout=6):
        if server["id"] in self.down:
            raise ClusterError(f"{server['name']}: unreachable")
        return self.infos[server["id"]]

    def in_maintenance(self):
        return {int(k): v for k, v in json.loads(self.db.get_setting("cluster_maintenance") or "{}").items()}

    def is_standby(self, sid):
        return sid in self.standby

    def local_data(self, app):
        return ["kept folders"] if app["id"] in self.data else []


def node(load=0.5, cpus=4, free=4000, apps=()):
    return {"cpus": cpus, "load": [load, load, load], "memory": {"available_mb": free}, "apps": list(apps)}


def build(tmp_path, count):
    """``count`` servers with the main one; the driven ones are 1..count-1 and can all take over."""
    db = Database(tmp_path / "mas.db")
    cluster = FakeCluster(db)
    for i in range(1, count):
        assert db.add_cluster_server(f"s{i}", f"http://10.0.0.{i + 1}:7070", "x", f"10.0.0.{i + 1}") == i
        cluster.infos[i] = node(load=0.5 + i / 10)
        cluster.standby.add(i)
        cluster.state_sent[i] = 1.0
    handed = []
    maintenance = ClusterMaintenance(cluster, lambda sid, actor: handed.append(sid) or {"apps": [], "held": []})
    maintenance.handed = handed
    return maintenance, cluster, db


def add_app(db, servers, app_id="web", **more):
    db.create_app(app_id, name=app_id, repo="acme/web", branch="main", type="nextjs", port=7100, mode="managed",
                  cluster=json.dumps(servers) if servers else None,
                  cluster_backends=json.dumps([f"10.0.0.{i + 1}:7300" for i in servers]) if servers else None, **more)
    rid = db.create_release(app_id, "manual", "admin", SHA)
    db.update_release(rid, status="live")
    db.update_app(app_id, current_release=rid)


def waves(plan):
    return [[s["id"] for s in w["servers"]] for w in plan["waves"]]


def backends(db, app_id="web"):
    return json.loads(db.get_app(app_id)["cluster_backends"] or "[]")


def test_two_servers_stop_one_after_the_other(tmp_path):
    m, cluster, db = build(tmp_path, 2)
    add_app(db, [1])
    plan = m.plan([0, 1])
    assert waves(plan) == [[1], [0]] and not plan["blocked"] and not plan["all_at_once"]
    assert plan["waves"][0]["remaining"] == ["main"] and plan["waves"][0]["load_percent"] == 28
    assert m.plan([1])["all_at_once"]


def test_four_servers_by_two_and_the_least_loaded_first(tmp_path):
    m, cluster, db = build(tmp_path, 4)
    cluster.infos[1] = node(load=1.5)
    assert waves(m.plan([1, 2, 3, 0])) == [[2, 3], [1], [0]]
    m.set_min_ratio(75, "admin")
    assert waves(m.plan([1, 2, 3])) == [[2], [3], [1]]
    with pytest.raises(ClusterError):
        m.set_min_ratio(0, "admin")


def test_each_app_stays_on_enough_servers(tmp_path):
    m, _, db = build(tmp_path, 4)
    add_app(db, [1, 2])  # on main, s1 and s2: stopping both leaves one of three
    assert waves(m.plan([1, 2, 3])) == [[1, 3], [2]]


def test_the_main_server_needs_a_successor(tmp_path):
    m, cluster, _ = build(tmp_path, 2)
    cluster.state_sent.clear()
    plan = m.plan([0])
    assert plan["waves"] == [] and "take the place" in plan["blocked"][0]["reason"]
    with pytest.raises(ClusterError, match="take the place"):
        m.start([0], True, "admin")
    cluster.state_sent[1] = 1.0
    assert m.start([0], False, "admin")["successor"] == {"id": 1, "name": "s1"} and m.handed == [1]


def test_the_successor_has_the_most_free_memory_and_the_main_server_goes_alone(tmp_path):
    m, cluster, _ = build(tmp_path, 3)
    cluster.infos[2] = node(free=9000)
    with pytest.raises(ClusterError, match="alone"):
        m.start([0, 1], True, "admin")
    m.start([0], False, "admin")
    assert m.handed == [2] and cluster.in_maintenance() == {}


def test_overload_is_refused_unless_forced(tmp_path):
    m, cluster, _ = build(tmp_path, 2)
    cluster.infos = {0: node(load=2.5), 1: node(load=2.5)}
    assert "overloaded: 125 %" in m.plan([1])["blocked"][0]["reason"]
    with pytest.raises(ClusterError, match="overloaded"):
        m.start([1], False, "admin")
    assert cluster.in_maintenance() == {}
    m.start([1], True, "admin")
    assert cluster.in_maintenance()[1]["by"] == "admin"


def test_little_memory_left_is_refused(tmp_path):
    m, cluster, _ = build(tmp_path, 2)
    cluster.infos[0] = node(free=100)
    assert "100 MB" in m.plan([1])["blocked"][0]["reason"]


def test_never_zero_servers_even_forced(tmp_path):
    m, cluster, _ = build(tmp_path, 1)
    with pytest.raises(ClusterError, match="no server would be left"):
        m.start([0], True, "admin")
    assert m.what_if() == [{"id": 0, "name": "main", "ok": False, "reason": "no server would be left in service",
                            "load_percent": None}]


def test_servers_in_maintenance_or_silent_do_not_count(tmp_path):
    m, cluster, _ = build(tmp_path, 3)
    m.start([1], False, "admin")
    with pytest.raises(ClusterError, match="only 1 of 3"):
        m.start([2], False, "admin")
    with pytest.raises(ClusterError, match="already in maintenance"):
        m.start([1], False, "admin")
    assert m.plan([1])["blocked"][0]["reason"] == "already in maintenance"
    cluster.down.add(2)  # already silent: stopping it takes nothing away
    plan = m.plan([2])
    assert waves(plan) == [[2]] and plan["waves"][0]["warnings"] == ["s2 does not answer already"]


def test_what_lives_on_one_server_only_is_said(tmp_path):
    m, cluster, db = build(tmp_path, 2)
    cluster.infos[1] = node(apps=[{"id": "web", "name": "web", "replica_of": "main"}, {"id": "own", "name": "own"}])
    add_app(db, [], "shop")
    add_app(db, [], "blog")
    cluster.data.add("shop")
    plan = m.plan([0, 1])
    assert plan["waves"][0]["warnings"] == ["Down while s1 is stopped (they run there only): own"]
    main = plan["waves"][1]["warnings"][0]
    assert "shop (its data is on this server)" in main and "blog" not in main


def test_what_if(tmp_path):
    m, cluster, _ = build(tmp_path, 3)
    assert [w["ok"] for w in m.what_if()] == [True, True, True]
    cluster.standby.clear()
    assert [w["ok"] for w in m.what_if()] == [False, True, True]


def test_drain_then_back_at_once(tmp_path):
    m, cluster, db = build(tmp_path, 3)
    add_app(db, [1, 2])
    assert m.start([1], False, "admin")["drained"] == ["web"]
    assert backends(db) == ["10.0.0.3:7300"] and cluster.deployer.refreshed == ["web"]
    # a deploy that was already running puts it back: drained again
    db.update_app("web", cluster_backends=json.dumps(["10.0.0.2:7300", "10.0.0.3:7300"]))
    assert m.enforce() == ["web"] and backends(db) == ["10.0.0.3:7300"] and m.enforce() == []
    cluster.down.add(1)
    with pytest.raises(ClusterError, match="unreachable"):
        m.end(1, "admin")
    assert 1 in cluster.in_maintenance()
    cluster.down.clear()
    cluster.infos[1] = node(apps=[{"id": "web", "name": "web", "replica_of": "main", "sha": SHA, "status": "live"}])
    assert m.end(1, "admin") == {"restored": ["web"], "deploying": [], "notes": []}
    assert sorted(backends(db)) == ["10.0.0.2:7300", "10.0.0.3:7300"] and cluster.deployer.queued == []
    assert cluster.in_maintenance() == {} and db.get_setting("cluster_drained") is None
    with pytest.raises(ClusterError, match="not in maintenance"):
        m.end(1, "admin")


def test_a_copy_left_behind_is_deployed_again_at_the_live_commit(tmp_path):
    m, cluster, db = build(tmp_path, 2)
    add_app(db, [1])
    m.start([1], False, "admin")
    assert backends(db) == []
    rid = db.create_release("web", "push", "admin", NEW)  # deployed during the maintenance
    db.update_app("web", current_release=rid)
    cluster.infos[1] = node(apps=[{"id": "web", "name": "web", "replica_of": "main", "sha": SHA, "status": "live"}])
    assert m.end(1, "admin")["deploying"] == ["web"]
    assert cluster.deployer.queued == [("web", "cluster", NEW)] and backends(db) == []


def test_nginx_refusing_undoes_everything(tmp_path):
    m, cluster, db = build(tmp_path, 2)
    add_app(db, [1], "api")
    add_app(db, [1], "web")
    cluster.deployer.broken.add("web")
    with pytest.raises(ClusterError, match="web: nginx -t failed"):
        m.start([1], False, "admin")
    assert backends(db, "api") == backends(db, "web") == ["10.0.0.2:7300"]
    assert cluster.in_maintenance() == {} and db.get_setting("cluster_drained") is None
