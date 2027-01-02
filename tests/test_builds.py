"""GitHub Actions jobs run on the servers of Mas (mas.builds, mas.buildhost)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from test_cluster import mas, pair, sealed  # noqa: F401 - two Mas servers, A drives B

from mas import auth
from mas.buildhost import IMAGE_SETTING, BuildError, BuildHost, cache_volume, check_packages, dockerfile
from mas.builds import MAX_ATTEMPTS, server_label
from mas.github import GitHubApp, GitHubError
from mas.host import CommandResult

REPO = "acme/app"
SECRET = "hook-secret"
JIT = "eyJqaXQ" + "A" * 60


class GitHub:
    def __init__(self):
        self.private, self.jobs, self.removed, self.fail, self.made = True, {}, [], None, []

    def installation_for(self, repo):
        return 7

    def is_private(self, installation_id, repo):
        return self.private

    def queued_jobs(self, installation_id, repo):
        return [j for j in self.jobs.values() if j["status"] == "queued"]

    def workflow_job(self, installation_id, repo, job_id):
        return self.jobs[job_id]

    def runner_config(self, installation_id, repo, name, labels):
        if self.fail:
            raise GitHubError(self.fail)
        self.made.append((name, labels))
        return 500 + len(self.made), JIT

    def delete_runner(self, installation_id, repo, runner_id):
        self.removed.append(runner_id)


class Runners:
    """The build host of a server, without Docker."""

    def __init__(self, **state):
        self.containers, self.started, self.stopped, self.cleared = {}, [], [], []
        self.state = {"ok": True, "problem": None, "arch": "x64", "cpus": 8, "available_mb": 12000, "free_gb": 90.0,
                      "image": "ready", "image_error": None, **state}
        self.fail = None

    def check(self, packages):
        return {**self.state, "containers": list(self.containers)}

    def prepare(self, packages):
        self.state["image"] = "building"

    def start(self, name, **spec):
        if self.fail:
            raise BuildError(self.fail)
        self.started.append((name, spec))
        self.containers[name] = {"state": "running", "job": None, "result": None, "oom": False, "log": "", "stop": None}

    def status(self, name):
        return self.containers.get(name) or {"state": "gone", "job": None, "result": None, "oom": False, "log": "",
                                             "stop": None}

    def stop(self, name):
        self.stopped.append(name)
        self.containers.pop(name, None)

    def clear_caches(self, repo=None):
        self.cleared.append(repo)
        return 1


def job(job_id, labels=("self-hosted", "mas"), **more):
    return {"id": job_id, "run_id": 9, "name": f"build {job_id}", "workflow_name": "Release", "head_branch": "main",
            "head_sha": "a" * 40, "html_url": f"https://github.com/{REPO}/actions/runs/9/job/{job_id}",
            "labels": list(labels), "status": "queued", "runner_name": None, "conclusion": None, **more}


@pytest.fixture
def one(tmp_path):
    client, app, db, host, headers = mas(tmp_path, "a")
    builds, gh, here = app.state.builds, GitHub(), Runners()
    builds.github, builds.here = lambda: gh, here
    builds.said = []
    builds.announce = lambda title, text: builds.said.append(title)
    assert client.put("/api/builds/settings", json={"enabled": True}, headers=headers).status_code == 200
    assert client.put("/api/builds/repos", json={"repo": REPO, "enabled": True}, headers=headers).status_code == 200
    builds._polled = 1e12  # looks at GitHub only when a test asks

    def event(action, body, private=True, repo=REPO):
        gh.jobs[body["id"]] = body
        return builds.on_webhook({"action": action, "workflow_job": body,
                                  "repository": {"full_name": repo, "private": private}})
    return type("One", (), {"client": client, "app": app, "db": db, "host": host, "h": headers, "builds": builds,
                            "gh": gh, "here": here, "event": staticmethod(event)})


def test_a_job_from_its_event_to_its_end(one):
    assert one.event("queued", job(1)) == {"ok": True, "queued": True}
    assert one.event("queued", job(1)) == {"ok": True, "queued": False}  # said twice
    one.builds.tick()
    [(name, spec)] = one.here.started
    assert spec["repo"] == REPO and spec["jit"] == JIT and spec["memory_mb"] == 4096 and spec["cpus"] == 4
    assert set(one.gh.made[0][1]) >= {"self-hosted", "mas", "linux", "x64"}
    assert one.db.list_builds()[0]["status"] == "starting"

    one.event("in_progress", job(1, runner_name=name, status="in_progress"))
    assert one.db.list_builds()[0]["status"] == "running"
    one.event("completed", job(1, runner_name=name, status="completed", conclusion="success"))
    assert one.db.list_builds()[0]["status"] == "running"  # until its container is gone
    one.here.containers[name] = {"state": "exited", "job": "build 1", "result": "success", "oom": False, "log": "done",
                                 "stop": None}
    one.builds.tick()
    [seen] = one.client.get("/api/builds").json()["builds"]
    assert seen["status"] == "success" and seen["server"] and seen["finished_at"] and one.here.stopped == [name]
    assert one.client.get(f"/api/builds/{seen['id']}/log").json() == {"log": "done"}
    assert JIT not in json.dumps(one.db.list_builds()) + one.client.get("/api/builds").text


def test_only_jobs_that_ask_for_mas_in_repositories_turned_on(one):
    for labels in (["ubuntu-latest"], ["self-hosted"], ["self-hosted", "mas", "windows"], ["self-hosted", "mas", "gpu"],
                   ["mas", "x64", "arm64"], "mas", [1]):
        assert one.event("queued", job(2, labels=labels) | {"labels": labels})["queued"] is False, labels
    assert one.builds.wanted(["self-hosted", "mas-prod-02"]) and one.builds.wanted(["Self-Hosted", "Mas", "X64", "Linux"])
    assert "ignored" in one.event("queued", job(3), repo="acme/other")
    assert "ignored" in one.event("queued", job(3), private=False)
    one.client.put("/api/builds/settings", json={"enabled": False}, headers=one.h)
    assert "ignored" in one.event("queued", job(3))
    assert one.db.list_builds() == []


def test_a_public_repository_never_builds(one):
    one.gh.private = False
    r = one.client.put("/api/builds/repos", json={"repo": "acme/open", "enabled": True}, headers=one.h)
    assert r.status_code == 400 and "public" in r.json()["detail"]
    one.event("queued", job(1))  # private when it was turned on, public since
    one.builds.tick()
    assert one.here.started == [] and one.gh.made == [] and one.builds.repos() == {}
    assert one.db.list_builds()[0]["status"] == "cancelled" and one.builds.said


def test_one_at_a_time_then_the_next(one):
    for i in (1, 2):
        one.event("queued", job(i))
    one.builds.tick()
    assert len(one.here.started) == 1
    second, first = one.db.list_builds()
    assert first["status"] == "starting" and second["status"] == "queued" and "finish" in second["note"]
    one.here.containers[first["runner"]] |= {"state": "exited", "job": "build 1", "result": "failure"}
    one.builds.tick()
    assert one.db.get_build(first["id"])["status"] == "failure" and len(one.here.started) == 2


def test_waits_for_memory_and_for_the_image(one):
    one.event("queued", job(1))
    one.here.state["available_mb"] = 2000
    one.builds.tick()
    assert "memory" in one.db.list_builds()[0]["note"]
    one.here.state |= {"available_mb": 9000, "image": "missing"}
    one.builds.tick()
    assert "preparing" in one.db.list_builds()[0]["note"] and one.here.state["image"] == "building"
    one.here.state["image"] = "ready"
    one.builds.tick()
    assert one.db.list_builds()[0]["status"] == "starting"


def test_github_gives_a_runner_another_job(one):
    one.client.put("/api/builds/settings", json={"concurrency": 2}, headers=one.h)
    for i in (1, 2):
        one.event("queued", job(i))
    one.builds.tick()
    b, a = one.db.list_builds()
    assert (a["job_id"], b["job_id"]) == (1, 2)
    one.event("in_progress", job(2, runner_name=a["runner"]))
    a, b = one.db.get_build(a["id"]), one.db.get_build(b["id"])
    assert (a["job_id"], a["name"], a["status"]) == (2, "build 2", "running")
    assert (b["job_id"], b["name"], b["status"]) == (1, "build 1", "starting")


def test_a_start_that_fails_is_tried_again_then_said(one):
    one.event("queued", job(1))
    one.here.fail = "no room"
    now = time.time()
    for i in range(MAX_ATTEMPTS):
        one.builds.tick(now + i * 300)
    [row] = one.db.list_builds()
    assert row["status"] == "error" and row["note"] == "no room" and len(one.builds.said) == 1
    assert len(one.gh.removed) == MAX_ATTEMPTS  # no runner left registered on GitHub
    one.here.fail = None
    assert one.client.post(f"/api/builds/{row['id']}/retry", headers=one.h).json()["status"] == "queued"
    one.builds.tick()
    assert one.db.list_builds()[0]["status"] == "starting"


def test_a_missing_permission_is_said_in_words(one):
    one.gh.fail = "GitHub API POST /app/installations/7/access_tokens: HTTP 422 The permissions requested are not granted"
    one.event("queued", job(1))
    one.builds.tick()
    assert "permission" in one.db.list_builds()[0]["note"] and "HTTP" not in one.db.list_builds()[0]["note"]


def test_time_limit_idle_runner_and_full_disk(one):
    now = time.time()
    one.event("queued", job(1))
    one.builds.tick(now)
    first = one.db.list_builds()[0]
    one.builds.tick(now + 400)  # GitHub gave it nothing
    assert one.here.stopped == [first["runner"]] and one.db.list_builds()[0]["status"] == "queued"
    one.builds.tick(now + 1000)
    row = one.db.list_builds()[0]
    one.here.containers[row["runner"]]["job"] = "build 1"
    one.builds.tick(now + 1010)
    assert one.db.list_builds()[0]["status"] == "running"
    one.builds.tick(now + 1000 + 61 * 60)
    row = one.db.list_builds()[0]
    assert row["status"] == "error" and "60 minutes" in row["note"] and not one.here.containers
    one.event("queued", job(2))
    one.builds.tick(now)
    one.here.containers[one.db.list_builds()[0]["runner"]]["stop"] = "the disk of the server is almost full (1 GB left)"
    one.builds.tick(now + 5)
    assert one.db.list_builds()[0]["status"] == "error" and "disk" in one.db.list_builds()[0]["note"]


def test_out_of_memory_is_explained(one):
    one.event("queued", job(1))
    one.builds.tick()
    row = one.db.list_builds()[0]
    one.here.containers[row["runner"]] |= {"state": "exited", "job": "build 1", "result": "failure", "oom": True}
    one.builds.tick()
    assert one.db.list_builds()[0]["status"] == "failure" and "out of memory" in one.db.list_builds()[0]["note"]


def test_cancel_in_mas_and_on_github(one):
    one.event("queued", job(1))
    bid = one.db.list_builds()[0]["id"]
    assert one.client.post(f"/api/builds/{bid}/cancel", headers=one.h).json()["status"] == "cancelled"
    assert one.client.post(f"/api/builds/{bid}/cancel", headers=one.h).status_code == 400
    one.event("queued", job(2))
    one.event("completed", job(2, status="completed", conclusion="cancelled"))
    one.builds.tick()
    assert [r["status"] for r in one.db.list_builds()] == ["cancelled", "cancelled"] and one.here.started == []


def test_jobs_github_never_announced_are_found(one):
    one.gh.jobs = {5: job(5), 6: job(6, labels=["ubuntu-latest"])}
    one.builds._polled = -1e9
    one.builds.tick()
    assert [r["job_id"] for r in one.db.list_builds()] == [5] and len(one.here.started) == 1


def test_a_restart_of_mas_finds_its_builds_again(one):
    from mas.builds import Builds
    one.event("queued", job(1))
    one.builds.tick()
    name = one.db.list_builds()[0]["runner"]
    one.here.containers["mas-build-999-dead"] = dict(one.here.containers[name])  # of no build Mas knows
    again = Builds(one.db, one.app.state.cluster, one.here, lambda: one.gh)
    again._polled = 1e12
    one.here.containers[name] |= {"state": "exited", "job": "build 1", "result": "success"}
    again.tick()
    assert one.db.list_builds()[0]["status"] == "success"
    one.event("queued", job(2))
    again.tick()
    assert "mas-build-999-dead" in one.here.stopped


def test_turning_a_repository_off_stops_its_builds_and_drops_its_cache(one):
    one.event("queued", job(1))
    one.builds.tick()
    one.client.put("/api/builds/repos", json={"repo": "ACME/app", "enabled": False}, headers=one.h)
    assert one.db.list_builds()[0]["status"] == "cancelled" and one.here.cleared == [REPO] and one.builds.repos() == {}


def test_settings_are_checked(one):
    for bad in ({"concurrency": 0}, {"memory_mb": 10}, {"timeout_min": 100000}, {"packages": ["x; rm -rf /"]},
                {"packages": ["--yes"]}, {"packages": ["a\nRUN evil"]}):
        assert one.client.put("/api/builds/settings", json=bad, headers=one.h).status_code == 400, bad
    saved = one.client.put("/api/builds/settings", json={"packages": ["libgtk-3-dev"], "skip": [0, 99]}, headers=one.h).json()
    assert saved["packages"] == ["libgtk-3-dev"] and saved["skip"] == [0]
    one.event("queued", job(1))
    one.builds.tick()
    assert "no server is allowed" in one.db.list_builds()[0]["note"]


def test_tokens_read_and_cancel_but_never_choose(one):
    uid = one.db.get_user("admin")["id"]
    heads = {}
    for scope in ("read", "create"):
        value = auth.new_api_token()
        one.db.create_api_token(scope, auth.hash_token(value), uid, scope, None)
        heads[scope] = {"Authorization": f"Bearer {value}"}
    one.event("queued", job(1))
    one.client.cookies.clear()
    bid = one.client.get("/api/builds", headers=heads["read"]).json()["builds"][0]["id"]
    assert one.client.post(f"/api/builds/{bid}/cancel", headers=heads["read"]).status_code == 403
    for path, body in (("/api/builds/repos", {"repo": "evil/x", "enabled": True}), ("/api/builds/settings", {"enabled": True})):
        assert one.client.put(path, json=body, headers=heads["create"]).status_code == 403
    assert one.client.post(f"/api/builds/{bid}/cancel", headers=heads["create"]).status_code == 200


def test_the_event_goes_through_the_signed_webhook(one):
    one.app.state.builds.cluster.config.github_webhook_secret = SECRET
    body = json.dumps({"action": "queued", "workflow_job": job(1), "repository": {"full_name": REPO, "private": True}}).encode()
    headers = {"X-GitHub-Event": "workflow_job", "X-GitHub-Delivery": "d1"}
    assert one.client.post("/api/github/webhook", content=body, headers=headers | {"X-Hub-Signature-256": "sha256=0"}).status_code == 401
    good = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    r = one.client.post("/api/github/webhook", content=body, headers=headers | {"X-Hub-Signature-256": good})
    assert r.json() == {"ok": True, "queued": True}


# -- several servers ------------------------------------------------------------------------------------


@pytest.fixture
def two(pair):  # noqa: F811
    a, b, ah, bh = pair["a"], pair["b"], pair["ah"], pair["bh"]
    b.put("/api/cluster/self", json={"name": "Prod 02", "address": "10.0.0.2"}, headers=bh)
    token = b.post("/api/cluster/tokens", json={"name": "from a"}, headers=bh).json()["token"]
    assert a.post("/api/cluster/servers", json={"url": "https://mas-b.example.com", "token": token}, headers=ah).status_code == 200
    builds, gh, here = pair["a_app"].state.builds, GitHub(), Runners()
    builds.github, builds.here, builds._polled = (lambda: gh), here, 1e12
    a.put("/api/builds/settings", json={"enabled": True}, headers=ah)
    a.put("/api/builds/repos", json={"repo": REPO, "enabled": True}, headers=ah)
    builds._polled = 1e12
    ran: list = []

    def docker(argv, timeout=None):
        joined = " ".join(argv)
        if argv[:2] == ["docker", "run"]:
            ran.append(argv)
            return CommandResult(0, "id\n")
        if "inspect" in argv and "container" in argv:
            return CommandResult(0, '{"Status": "exited", "OOMKilled": false}')
        if argv[:2] == ["docker", "logs"]:
            return CommandResult(0, "2027-01-02: Running job: build 1\n2027-01-02: Job build 1 completed with result: Succeeded\n")
        if argv[:3] == ["docker", "network", "inspect"]:
            return CommandResult(0, "mas-builds false\n")
        return CommandResult(0, "") if argv[0] in ("docker", "iptables") else CommandResult(1, "", joined)

    b_host = pair["b_app"].state.cluster.host
    b_host.run = docker
    b_host.write_text("/usr/bin/docker", "")
    b_host.write_text("/usr/sbin/iptables", "")
    pair["b_db"].set_setting(IMAGE_SETTING, json.dumps({"tag": BuildHost.tag([]), "at": time.time()}))
    envs: list = []
    b_host.stream_hooks.append(lambda argv, cwd, env: envs.append(env))
    return {**pair, "builds": builds, "gh": gh, "here": here, "ran": ran, "envs": envs, "b_host": b_host, "token": token}


def queue(two, body):
    two["gh"].jobs[body["id"]] = body
    two["builds"].on_webhook({"action": "queued", "workflow_job": body, "repository": {"full_name": REPO, "private": True}})


def test_another_server_builds_before_the_main_one(two):
    queue(two, job(1))
    two["builds"].tick()
    row = two["a_db"].list_builds()[0]
    assert row["status"] == "starting" and two["here"].started == [], row["note"]
    [argv] = two["ran"]
    line = " ".join(argv)
    assert JIT not in line and two["envs"][-1]["ACTIONS_RUNNER_INPUT_JITCONFIG"] == JIT
    assert "--privileged" not in line and "docker.sock" not in line and "--network mas-builds" in line
    assert "--memory 4096m --memory-swap 4096m" in line and f"{cache_volume(REPO)}:/cache" in line
    two["builds"].tick()
    seen = two["a"].get("/api/builds").json()["builds"][0]
    assert (seen["status"], seen["server"]) == ("success", "Prod 02")


def test_a_label_chooses_the_server(two):
    assert server_label("Prod 02") == "mas-prod-02"
    here = server_label(two["a_app"].state.cluster.name())
    queue(two, job(1, labels=["self-hosted", here]))
    queue(two, job(2, labels=["self-hosted", "mas-nowhere"]))
    two["builds"].tick()
    assert len(two["here"].started) == 1 and two["ran"] == []
    assert "mas-nowhere" in two["a_db"].list_builds()[0]["note"]


def test_a_server_that_falls_silent(two):
    now = time.time()
    queue(two, job(1))
    two["builds"].tick(now)
    two["builds"].cluster.opener = lambda *a: (_ for _ in ()).throw(OSError("no route"))
    two["builds"].tick(now + 60)
    assert two["a_db"].list_builds()[0]["status"] == "starting"  # a short cut is forgiven
    two["builds"].tick(now + 1200)
    assert two["a_db"].list_builds()[0]["status"] == "error"


def test_only_the_main_server_starts_builds_there(two):
    spec = {"repo": REPO, "jit": JIT, "memory_mb": 1024, "cpus": 1, "packages": []}
    assert two["b"].put("/api/cluster/builds/mas-build-1-a", json=spec, headers=two["bh"]).status_code == 401
    assert sealed(two["b"], "masc_wrong", "GET", "/api/cluster/builds/mas-build-1-a")[0] == 401
    for name, change in (("evil", {}), ("mas-build-1-a", {"repo": "--privileged"}), ("mas-build-1-a", {"jit": "a b"}),
                         ("mas-build-1-a", {"packages": ["a b"]}), ("mas-build-1-a", {"cpus": 0})):
        with pytest.raises(BuildError):
            two["builds"]._on(1, "start", name, **(spec | change))
    assert two["ran"] == []


# -- the containers -----------------------------------------------------------------------------------------


def test_no_build_without_its_closed_network(two):
    host, real = BuildHost(two["b_host"], two["b_db"]), two["b_host"].run
    two["b_host"].run = lambda argv, timeout=None: CommandResult(1, "", "denied") if argv[0] == "iptables" else real(argv, timeout)
    with pytest.raises(BuildError, match="kept away from your network"):
        host.start("mas-build-1-a", REPO, JIT, 1024, 1.0, [])
    two["b_host"].run = lambda argv, timeout=None: CommandResult(0, "br-other true") if "network" in argv else real(argv, timeout)
    with pytest.raises(BuildError, match="in the way"):
        host.start("mas-build-1-a", REPO, JIT, 1024, 1.0, [])
    assert two["ran"] == []


def test_the_image_and_its_packages():
    text = dockerfile(check_packages(["openjdk-21-jdk-headless"]))
    assert "openjdk-21-jdk-headless" in text and text.rstrip().endswith("USER runner")
    assert BuildHost.tag([]) != BuildHost.tag(["clang"])


def test_builds_are_not_listed_as_services():
    from mas.collectors.docker import parse_containers
    assert parse_containers([{"Id": "a" * 64, "Names": ["/mas-build-1-a"], "Labels": {"mas.build": "x"}}]) == []


# -- GitHub ------------------------------------------------------------------------------------------------------


def test_the_usual_token_never_carries_administration(monkeypatch):
    monkeypatch.setattr("mas.github.app_jwt", lambda *a: "jwt")
    calls: list = []

    def opener(method, url, headers, body):
        data = json.loads(body) if body else None
        calls.append((method, url.removeprefix("https://api.github.com"), headers.get("Authorization"), data))
        if url.endswith("/access_tokens"):
            asked = (data or {}).get("permissions")
            return 201, {"token": "ghs_" + ("admin" if asked == {"administration": "write"} else "less" if asked else "all"),
                         "permissions": asked or {"contents": "write", "administration": "write", "actions": "read"}}
        if url.endswith("/generate-jitconfig"):
            return 201, {"runner": {"id": 42}, "encoded_jit_config": JIT}
        return 200, {"private": True}

    gh = GitHubApp(1, b"", opener)
    assert gh.token(7) == "ghs_less" and gh.token(7) == "ghs_less"
    assert calls[1][:3] == ("DELETE", "/installation/token", "token ghs_all")
    assert calls[2][3] == {"permissions": {"contents": "write", "actions": "read"}} and len(calls) == 3
    assert gh.runner_config(7, REPO, "mas-build-1-a", ["mas"]) == (42, JIT)
    asked, made, revoked = calls[3:]
    assert asked[3] == {"repositories": ["app"], "permissions": {"administration": "write"}}
    assert made[1] == f"/repos/{REPO}/actions/runners/generate-jitconfig" and made[2] == "token ghs_admin"
    assert revoked[:3] == ("DELETE", "/installation/token", "token ghs_admin")


def test_setup_says_what_is_missing(one):
    one.gh.app_info = lambda: {"slug": "mas-x", "owner": {"login": "acme", "type": "User"}, "events": ["push"],
                               "permissions": {"contents": "write", "actions": "write"}}
    one.gh.installations = lambda: [{"account": {"login": "acme"}, "permissions": {"actions": "read"},
                                     "html_url": "https://github.com/settings/installations/7"}]
    seen = one.client.get("/api/builds/setup").json()
    assert seen["missing"] == ["administration"] and seen["event"] is False and seen["accept"] == []
    assert seen["app_url"] == "https://github.com/settings/apps/mas-x/permissions"
    one.gh.app_info = lambda: {"slug": "mas-x", "events": ["workflow_job"],
                               "permissions": {"administration": "write", "actions": "read"}}
    seen = one.client.get("/api/builds/setup?fresh=true").json()
    assert seen["missing"] == [] and seen["accept"] == [{"account": "acme", "url": "https://github.com/settings/installations/7"}]
