"""Preview deployments: one copy of an app per pull request, removed when it closes."""

from __future__ import annotations

import time

from tests.test_deploy import SHA1, SHA2, api, signed  # noqa: F401 - the api fixture

HEADERS = {"X-GitHub-Event": "pull_request"}


def pr_event(action="opened", number=7, head_repo="acme/web", branch="feature-x", sha=SHA1, draft=False):
    return {"action": action, "repository": {"full_name": "acme/web"},
            "pull_request": {"number": number, "draft": draft, "user": {"login": "alice"}, "base": {"ref": "main"},
                             "head": {"ref": branch, "sha": sha, "repo": {"full_name": head_repo}}}}


def send(client, body):
    raw, sig = signed(body)
    return client.post("/api/github/webhook", content=raw, headers={**HEADERS, "X-Hub-Signature-256": sig}).json()


def setup(api, enabled=True):  # noqa: F811
    client, db, queued, h = api
    removed = []
    client.app.state.deployer.remove_app = lambda app_id, purge_files=False: (removed.append(app_id), db.delete_app(app_id), [])[2]
    r = client.post("/api/apps", json={"id": "web", "repo": "acme/web", "branch": "main", "installation_id": 9,
                                       "domain": "web.example.com", "type": "static", "env": "SECRET=prod\n"}, headers=h)
    assert r.status_code == 200, r.text
    queued.clear()
    if enabled:
        assert client.put("/api/apps/web/previews", json={"enabled": True, "max": 2}, headers=h).status_code == 200
    return client, db, queued, h, removed


def test_off_by_default(api):  # noqa: F811
    client, db, queued, h, _ = setup(api, enabled=False)
    assert send(client, pr_event())["previews"] == []
    assert db.get_app("web-pr7") is None and queued == []


def test_opened_creates_a_preview_without_the_secrets(api):  # noqa: F811
    client, db, queued, h, _ = setup(api)
    assert send(client, pr_event())["previews"] == ["web-pr7"]
    prev = db.get_app("web-pr7")
    assert prev["domain"] == "pr7.web.example.com" and prev["branch"] == "feature-x"
    assert prev["environment"] == "preview" and prev["env"] is None  # production variables are not copied
    assert queued == [("web-pr7", "create", SHA1)]
    assert client.get("/api/apps/web/previews").json()["previews"][0]["pr"] == 7
    # a push to the pull request's branch redeploys the preview through the usual path
    push = {"ref": "refs/heads/feature-x", "after": SHA2, "repository": {"full_name": "acme/web"}, "pusher": {"name": "alice"}}
    raw, sig = signed(push)
    client.post("/api/github/webhook", content=raw, headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": sig})
    assert queued[-1] == ("web-pr7", "push", SHA2)


def test_variables_copied_only_when_asked(api):  # noqa: F811
    client, db, queued, h, _ = setup(api)
    client.put("/api/apps/web/previews", json={"enabled": True, "env": True, "max": 2}, headers=h)
    send(client, pr_event())
    assert db.get_app("web-pr7")["env"] == db.get_app("web")["env"]


def test_a_bot_pull_request_never_gets_the_variables(api):  # noqa: F811
    client, db, queued, h, _ = setup(api)
    event = pr_event()
    event["pull_request"]["user"] = {"login": "dependabot[bot]", "type": "Bot"}
    # off by default: a dependency update's install scripts would run here with no click
    assert send(client, event)["previews"] == [] and db.get_app("web-pr7") is None and queued == []
    assert client.get("/api/apps/web/previews").json()["bots"] is False
    client.put("/api/apps/web/previews", json={"enabled": True, "env": True, "max": 2, "bots": True}, headers=h)
    event = pr_event(action="reopened")
    event["pull_request"]["user"] = {"login": "dependabot[bot]", "type": "Bot"}
    assert send(client, event)["previews"] == ["web-pr7"]
    assert db.get_app("web-pr7")["env"] is None  # and even then, never the variables
    # a later change of the other settings keeps the choice
    client.put("/api/apps/web/previews", json={"enabled": True, "max": 3}, headers=h)
    assert client.get("/api/apps/web/previews").json()["bots"] is True


def test_bots_are_known_by_type_or_name():
    from mas.previews import is_bot
    assert is_bot({"user": {"login": "renovate[bot]"}}) and is_bot({"user": {"login": "x", "type": "Bot"}})
    assert is_bot({"user": {"login": "project_42_bot_1a2b"}})  # a GitLab project access token
    assert not is_bot({"user": {"login": "alice", "type": "User"}}) and not is_bot({})


def test_forks_drafts_and_limit(api):  # noqa: F811
    client, db, queued, h, _ = setup(api)
    assert send(client, pr_event(head_repo="mallory/web"))["ignored"] == "pull request from a fork"
    assert send(client, pr_event(draft=True))["ignored"] == "draft"
    assert db.get_app("web-pr7") is None
    send(client, pr_event(number=1, branch="a"))
    send(client, pr_event(number=2, branch="b"))
    assert send(client, pr_event(number=3, branch="c"))["previews"] == []  # max 2
    assert db.get_app("web-pr3") is None


def test_closing_removes_the_preview_and_deleting_the_app_too(api):  # noqa: F811
    client, db, queued, h, removed = setup(api)
    send(client, pr_event(number=1, branch="a"))
    send(client, pr_event(number=2, branch="b"))
    assert send(client, pr_event("closed", number=1))["removed"] == ["web-pr1"]
    assert removed == ["web-pr1"] and db.get_app("web-pr1") is None
    assert client.delete("/api/apps/web?purge=true", headers=h).status_code == 200
    assert "web-pr2" in removed


def test_never_touches_an_app_that_has_the_preview_id(api):  # noqa: F811
    client, db, queued, h, _ = setup(api)
    db.create_app("web-pr7", name="mine", repo="acme/other", branch="main", type="static")
    assert send(client, pr_event())["previews"] == []
    assert queued == [] and db.get_app("web-pr7")["repo"] == "acme/other"


def test_allowed_addresses_are_validated_and_listed(api):  # noqa: F811
    client, db, queued, h, _ = setup(api)
    put = lambda allow: client.put("/api/apps/web/previews", json={"enabled": True, "allow": allow}, headers=h)  # noqa: E731
    assert put(["0.0.0.0/0"]).status_code == 400  # not the whole internet
    assert put(["0.0.0.0/1", "128.0.0.0/1"]).status_code == 400 and put(["::/1"]).status_code == 400  # nor in halves
    assert put(["::/0"]).status_code == 400
    assert put(["nope"]).status_code == 400
    r = put(["203.0.113.7", " 198.51.100.0/24 ", "203.0.113.7", "2001:db8::/32"])
    assert r.status_code == 200 and r.json()["allow"] == ["203.0.113.7", "198.51.100.0/24", "2001:db8::/32"]
    got = client.get("/api/apps/web/previews").json()
    assert got["allow"] == r.json()["allow"] and got["your_ip"]  # the address of the caller, to add in one click


def test_preview_vhost_only_serves_the_allowed_addresses(api):  # noqa: F811
    from mas.deploy import app_paths
    from mas.models import ServiceType
    client, db, queued, h, _ = setup(api)
    client.put("/api/apps/web/previews", json={"enabled": True, "allow": ["203.0.113.7"]}, headers=h)
    send(client, pr_event())
    deployer = client.app.state.deployer
    body = deployer._vhost_body(db.get_app("web-pr7"), ServiceType.STATIC, app_paths(deployer.config, "web-pr7"))
    assert "allow 203.0.113.7;" in body and "allow 127.0.0.1;" in body and "deny all;" in body
    assert 'add_header X-Robots-Tag "noindex, nofollow" always;' in body
    # the dot-files location already refuses: an "allow" before it would open it
    dots = body.split("location ~ /\\.(?!well-known) {")[1].split("}")[0]
    assert "allow" not in dots
    # the production app stays open
    assert "allow" not in deployer._vhost_body(db.get_app("web"), ServiceType.STATIC, app_paths(deployer.config, "web"))


def test_sweep_removes_previews_of_closed_pull_requests(api):  # noqa: F811
    client, db, queued, h, removed = setup(api)
    client.put("/api/apps/web/previews", json={"enabled": True, "max": 5}, headers=h)
    for n, branch in ((1, "a"), (2, "b"), (3, "c")):
        send(client, pr_event(number=n, branch=branch))
    db.update_app("web", installation_id=9)
    states = {1: "open", 2: "closed", 3: "gone"}

    class FakeGitHub:
        def pull_state(self, installation_id, repo, number):
            assert (installation_id, repo) == (9, "acme/web")
            return states[number]

    previews = client.app.state.previews
    previews.github_client = lambda: FakeGitHub()
    assert sorted(previews.sweep(force=True)) == ["web-pr2", "web-pr3"]
    assert db.get_app("web-pr1") and removed == ["web-pr2", "web-pr3"]
    assert previews.sweep(now=time.time() + 60) == []  # looked at a minute ago: not again before 30 minutes
    # GitHub unreachable: nothing is removed
    class Down:
        def pull_state(self, *a):
            from mas.github import GitHubError
            raise GitHubError("HTTP 502")
    previews.github_client = lambda: Down()
    assert previews.sweep(force=True) == [] and db.get_app("web-pr1")
    # the app they belong to is gone: they go too
    db.delete_app("web")
    assert previews.sweep(force=True) == ["web-pr1"]
