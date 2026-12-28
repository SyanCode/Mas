"""One update for the whole cluster (mas.clusterupdate)."""

from __future__ import annotations

import time

import pytest

from mas.cluster import ClusterError
from mas.clusterupdate import SETTING, ClusterUpdate
from mas.webupdate import UpdateError
from test_cluster import mas, sealed


class FakeUpdater:
    def __init__(self):
        self.started, self.busy = [], False

    def status_busy(self):
        return self.busy

    def start(self, actor):
        self.started.append(actor)
        return {"started": True}

    def progress(self):
        return {"state": "done", "log": "Mas updated"}


@pytest.fixture
def whole(tmp_path):
    _, app, db, _, _ = mas(tmp_path, "a")
    cluster, calls, answers = app.state.cluster, [], {}
    cluster.configure("prod-01", "10.0.0.1")
    for n in (2, 3):
        db.add_cluster_server(f"prod-0{n}", f"http://10.0.0.{n}:7070", "x", f"10.0.0.{n}")

    def call(server, method, path, body=None, timeout=15):
        calls.append((server["name"], method))
        queue = answers.get((server["name"], method))
        got = (queue.pop(0) if len(queue) > 1 else queue[0]) if queue else {"state": "done", "log": ""}
        if isinstance(got, Exception):
            raise got
        return got
    cluster._call = call
    update = ClusterUpdate(cluster, FakeUpdater(), poll_every=0.01)

    def run():
        update.start("admin")
        update.thread.join(10)
        return update.progress()
    return update, run, calls, answers, db


def test_the_others_first_then_this_one(whole):
    update, run, calls, answers, _ = whole
    answers[("prod-02", "GET")] = [{"state": "running", "log": ""}, ClusterError("prod-02: unreachable"),
                                   {"state": "done", "log": ""}]
    got = run()
    assert [c for c in calls if c[1] == "POST"] == [("prod-02", "POST"), ("prod-03", "POST")]
    assert calls.index(("prod-03", "POST")) > max(i for i, c in enumerate(calls) if c == ("prod-02", "GET"))
    assert update.updater.started == ["admin"] and got["state"] == "done"
    assert "prod-02: updated" in got["log"] and "Mas updated" in got["log"]


def test_a_failure_stops_everything(whole):
    update, run, calls, answers, _ = whole
    answers[("prod-02", "GET")] = [{"state": "failed", "log": "x\nthe previous version is back"}]
    got = run()
    assert got["state"] == "failed" and "the previous version is back" in got["log"]
    assert ("prod-03", "POST") not in calls and update.updater.started == []


def test_a_server_that_cannot_be_asked_is_left_out(whole):
    update, run, calls, answers, _ = whole
    answers[("prod-02", "POST")] = [ClusterError("prod-02: Not Found")]
    answers[("prod-03", "POST")] = [ClusterError("prod-03: unreachable (timed out)")]
    got = run()
    assert "too old" in got["log"] and "unreachable" in got["log"] and update.updater.started == ["admin"]


def test_a_silent_server_and_an_interrupted_run(whole, monkeypatch):
    update, run, _, answers, db = whole
    monkeypatch.setattr("mas.clusterupdate.SILENT", 0.05)
    answers[("prod-02", "GET")] = [ClusterError("prod-02: unreachable")]
    assert "does not answer anymore" in run()["log"] and update.updater.started == []
    db.set_setting(SETTING, '{"phase": "peers", "lines": ["prod-02: updating"]}')  # this server restarted meanwhile
    again = ClusterUpdate(update.cluster, FakeUpdater())
    assert again.progress()["state"] == "failed" and "interrupted" in again.progress()["log"]


def test_one_at_a_time_and_a_lone_server(whole):
    update, _, _, _, db = whole
    update.updater.busy = True
    with pytest.raises(UpdateError, match="already"):
        update.start("admin")
    update.updater.busy = False
    for server in db.list_cluster_servers():
        db.delete_cluster_server(server["id"])
    update.start("admin")
    assert update.thread is None and update.updater.started == ["admin"]
    assert update.progress() == {"state": "done", "log": "Mas updated"}


def test_only_the_primary_can_ask(tmp_path):
    client, app, db, host, headers = mas(tmp_path, "b")
    host._commands = {"systemctl is-active mas-self-update": {"output": "inactive", "returncode": 3},
                      "systemd-run *": {"output": "ok"}, **host._commands}
    app.state.cluster.config.db_path = db.path
    token = client.post("/api/cluster/tokens", json={"name": "a"}, headers=headers).json()["token"]
    assert client.post("/api/cluster/update", headers=headers).status_code == 401  # nor a session, nor a stranger
    code, got = sealed(client, token, "POST", "/api/cluster/update")
    assert code == 200 and got == {"started": True}
    run = next(c for c in host.executed if c[0] == "systemd-run")
    assert run[-1] == "self-update"
    host._commands["systemctl is-active mas-self-update"] = {"output": "active"}
    assert sealed(client, token, "GET", "/api/cluster/update")[1]["state"] == "running"


def test_versions_seen(whole):
    update, _, _, _, _ = whole
    update.cluster.source_sha = lambda: "a" * 40
    update.cluster.self_info = lambda s, timeout=6: {"sha": ("a" if s["name"] == "prod-02" else "b") * 40}
    update.status({"busy": False})
    for _ in range(100):
        if update._seen:
            break
        time.sleep(0.02)
    got = update.status({"busy": False})
    assert got["servers"] == ["prod-02", "prod-03"] and got["servers_behind"] == ["prod-03"]
