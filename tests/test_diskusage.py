"""What takes room on the disk: du parsed into a tree, labelled with what Mas knows."""

from __future__ import annotations

import server
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.diskusage import parse, tree
from mas.host import FixtureHost

DU = """\
104857600\t/
52428800\t/var
40000000\t/var/lib
39000000\t/var/lib/docker
10000000\t/var/log
20971520\t/srv
20000000\t/srv/mas
15000000\t/srv/mas/apps
5000\t/srv/tiny
12\t/var/empty
"""


def test_du_becomes_a_tree_of_the_biggest_folders():
    sizes = parse(DU + "garbage line\n")
    t = tree(sizes, {"/var/lib/docker": "Docker"})
    assert t["path"] == "/" and t["bytes"] == 104857600 * 1024
    assert [c["path"] for c in t["children"]] == ["/var", "/srv"]  # biggest first; under 1% left out
    var = t["children"][0]
    assert [c["path"] for c in var["children"]] == ["/var/lib", "/var/log"]
    assert var["children"][0]["children"][0] == {"path": "/var/lib/docker", "bytes": 39000000 * 1024, "label": "Docker"}


def test_the_disk_is_measured_on_demand_by_a_person(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    root = str(host.real("/")).rstrip("/")
    apps = f"{root}/srv/mas/apps"
    host.makedirs("/srv/mas/apps")
    host._commands = {f"du -x -k -d 1 {apps}": {"output": f"15000000\t{apps}\n9000000\t{apps}/web\n"},
                      "du -x -k -d 1 *": {"output": ""},
                      "du -x -k -d 3 *": {"output": "".join(f"{n}\t{root}{p if p != '/' else ''}\n" for n, p in (
        line.split("\t") for line in DU.splitlines()))}, **host._commands}
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password("correct horse battery"))
    db.create_app("web", name="web", repo="a/web", branch="main", type="static", mode="managed")
    app = create_app(host, Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key"), db, background=False)
    client = TestClient(app)
    csrf = client.post("/api/login", json={"username": "admin", "password": "correct horse battery"}).json()["csrf"]
    assert client.get("/api/disk/usage").json() == {"tree": None}  # nothing measured yet
    out = client.get("/api/disk/usage", params={"refresh": 1}).json()
    srv = next(c for c in out["tree"]["children"] if c["path"] == "/srv")
    mas = srv["children"][0]
    assert mas["path"] == "/srv/mas" and mas["children"][0]["label"].startswith("Sites deployed by Mas")
    web = mas["children"][0]["children"][0]  # one level further under the folders of Mas: each site
    assert web["path"] == "/srv/mas/apps/web" and web["params"] == {"id": "web", "n": 5}
    assert client.get("/api/disk/usage").json()["measured_at"] == out["measured_at"]  # kept
    # a token reads the last measure, but never starts one
    client.cookies.clear()
    token = auth.new_api_token()
    db.create_api_token("ro", auth.hash_token(token), db.get_user("admin")["id"], "read", None)
    bearer = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/disk/usage", headers=bearer).status_code == 200
    assert client.get("/api/disk/usage", params={"refresh": 1}, headers=bearer).status_code == 403
    assert csrf
    # a read-only account reads it too, and never starts one either
    db.create_user("eve", auth.hash_password("correct horse battery"), role="viewer")
    client.post("/api/login", json={"username": "eve", "password": "correct horse battery"})
    assert client.get("/api/disk/usage").status_code == 200
    assert client.get("/api/disk/usage", params={"refresh": 1}).status_code == 403
