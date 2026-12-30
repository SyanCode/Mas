"""mas.json: the memory an app asks for, and its helper on the other servers of the cluster (mas.helpers)."""

from __future__ import annotations

import json

import pytest
from test_cluster import SHA, FakeGitHub, pair  # noqa: F401 - two Mas servers, A drives B

from mas import auth
from mas.deploy import ReleaseLog
from mas.envcrypt import decrypt_env, encrypt_env, load_fernet
from mas.helpers import ManifestError, helper_id, parse

FILE = {"memory_mb": 1024, "always_on": True,
        "helper": {"build": "sh build_helper.sh", "start": "python -m web.helper", "memory_mb": 2048}}


class GitHub(FakeGitHub):
    def clone_token(self, installation_id, repo):
        return "ghs_clone_token_for_b", lambda: None


def test_what_the_file_may_say():
    assert parse('{"other": 1}') == {"memory_mb": None, "always_on": False}
    assert parse(json.dumps(FILE))["helper"]["start"] == "python -m web.helper"
    for bad in ("[]", "{", '{"memory_mb": "1G"}', '{"memory_mb": true}', '{"helper": {}}', '{"helper": {"start": "a\\nb"}}',
                '{"helper": {"start": "x", "memory_mb": 1}}'):
        with pytest.raises(ManifestError):
            parse(bad)


def test_ids_stay_valid_app_ids():
    from mas.deploy import APP_ID_RE
    for app_id in ("clippy", "a" * 24, "abcdefghi-klmnopqrstuvwx"):
        assert APP_ID_RE.fullmatch(helper_id(app_id)) and helper_id(app_id).endswith("-helper")


@pytest.fixture
def shared(pair, tmp_path):  # noqa: F811
    a, b, ah, bh = pair["a"], pair["b"], pair["ah"], pair["bh"]
    b.put("/api/cluster/self", json={"name": "b", "address": "10.0.0.2"}, headers=bh)
    a.put("/api/cluster/self", json={"name": "a", "address": "10.0.0.1"}, headers=ah)
    token = b.post("/api/cluster/tokens", json={"name": "from a"}, headers=bh).json()["token"]
    assert a.post("/api/cluster/servers", json={"url": "https://mas-b.example.com", "token": token},
                  headers=ah).status_code == 200
    pair["a_app"].state.deployer.github = lambda: GitHub()
    db, host = pair["a_db"], pair["a_host"]
    fernet = load_fernet(host, "/etc/mas/secret.key")
    db.create_app("web", name="web", repo="acme/web", branch="main", installation_id=7, domain="web.example.com",
                  type="python", start_command="python app.py", port=7100, mode="managed",
                  env=encrypt_env(fernet, {"API_KEY": "s3cr3t"}),
                  resources=json.dumps({"memory_mb": 256, "sleep_after_min": 30}))
    helpers = pair["a_app"].state.helpers
    helpers.kick = lambda: None  # rounds are run by hand
    helpers.poll = 0

    def deploy(manifest=FILE, sha=SHA):
        rel = f"/srv/mas/apps/web/releases/{sha}"
        host.write_text(f"{rel}/mas.json", manifest if isinstance(manifest, str) else json.dumps(manifest))
        rlog = ReleaseLog(tmp_path / "log")
        env = helpers.on_deploy(db.get_app("web"), rel, rlog)
        rid = db.create_release("web", "manual", "admin", sha)
        db.update_release(rid, status="live")
        db.update_app("web", current_release=rid)
        return env, (tmp_path / "log").read_text()

    b_db = pair["b_db"]
    real = b_db.create_release

    def built(app_id, *args, **kw):  # B "builds" at once
        rid = real(app_id, *args, **kw)
        b_db.update_release(rid, status="live")
        b_db.update_app(app_id, current_release=rid)
        return rid

    b_db.create_release = built
    return {**pair, "helpers": helpers, "deploy": deploy, "host": host}


def puts(pair):  # noqa: F811
    return [body for method, url, body in pair["sent"] if method == "PUT" and "/copies/" in url]


def test_a_helper_follows_its_app(shared):
    env, log = shared["deploy"]()
    assert len(env["MAS_HELPER_TOKEN"]) >= 32 and "helper" in log
    assert env["MAS_HELPER_TOKEN"] not in log + str(shared["a_db"].get_setting("helpers:web"))
    helpers, b_db = shared["helpers"], shared["b_db"]
    assert any("live at" in n for n in helpers.round())
    [body] = puts(shared)
    # its own commands, and none of the variables of the app
    assert body["spec"]["start_command"] == "python -m web.helper" and body["spec"]["build_command"] == "sh build_helper.sh"
    assert body["spec"]["env"] == {**env, "MAS_MAIN_URL": "https://web.example.com", "MAS_MAIN_ADDRESS": "10.0.0.1"}
    assert "s3cr3t" not in json.dumps(body)
    copy = b_db.get_app("web-helper")
    assert copy["replica_of"] == "a" and copy["bind"] == "10.0.0.2" and json.loads(copy["resources"])["memory_mb"]
    assert decrypt_env(load_fernet(shared["b_app"].state.cluster.host, "/etc/mas/secret.key"), copy["env"]) == body["spec"]["env"]
    assert helpers.round() == [] and len(puts(shared)) == 1  # nothing changed: nothing to build

    again, _ = shared["deploy"](sha="b" * 40)  # a new version of the app: the same token, the helper follows
    assert again == env
    helpers.round()
    assert [p["sha"] for p in puts(shared)] == [SHA, "b" * 40]

    b_db.create_release = lambda *a, **k: 1 / 0
    b_db.update_app("web-helper", current_release=None)  # its copy was lost there: noticed at the next look
    shared["a"].put("/api/apps/web/helpers", json={"enabled": False}, headers=shared["ah"])
    assert helpers.round() == ["web-helper: removed from b"] and b_db.get_app("web-helper") is None
    assert shared["a"].get("/api/apps/web/helpers").json()["servers"][0]["status"] == "off"


def test_a_failed_helper_waits_before_another_try(shared):
    shared["deploy"]()
    helpers = shared["helpers"]
    shared["a_app"].state.deployer.github = lambda: None
    helpers.round(now=1000.0)
    state = shared["a"].get("/api/apps/web/helpers").json()["servers"][0]
    assert state["status"] == "failed" and state["error"]
    assert helpers.round(now=state["at"] + 60) == [] and len(helpers.round(now=state["at"] + 3600)) == 1
    shared["a"].put("/api/apps/web/helpers", json={"enabled": True}, headers=shared["ah"])  # asked: at once
    assert len(helpers.round()) == 1


def test_memory_and_sleep_are_asked_once(shared):
    db = shared["a_db"]
    _, log = shared["deploy"]()
    res = json.loads(db.get_app("web")["resources"])
    total = shared["helpers"]._total_mb()
    assert res == {"memory_mb": max(256, min(1024, total // 2) if total else 1024)} and "sleep turned off" in log
    db.update_app("web", resources=json.dumps({"memory_mb": 300, "sleep_after_min": 60}))  # a person's choice since
    shared["deploy"](sha="b" * 40)
    assert json.loads(db.get_app("web")["resources"]) == {"memory_mb": 300, "sleep_after_min": 60}


def test_a_wrong_or_missing_file_never_stops_a_deploy(shared, tmp_path):
    env, log = shared["deploy"]("{oops")
    assert env == {} and "ignored" in log and shared["helpers"].round() == []
    shared["deploy"]()
    shared["helpers"].round()
    shared["host"].write_text("/srv/mas/apps/web/releases/none/x", "")
    assert shared["helpers"].on_deploy(shared["a_db"].get_app("web"), "/srv/mas/apps/web/releases/none",
                                       ReleaseLog(tmp_path / "other")) == {}
    assert shared["helpers"].round() == ["web-helper: removed from b"]  # no longer declared


def test_the_file_is_never_read_through_a_link(shared, tmp_path):
    host = shared["host"]
    host.write_text("/etc/secret.json", json.dumps(FILE))
    host.write_text("/srv/mas/apps/web/releases/r/x", "")
    host.symlink_atomic("/etc/secret.json", "/srv/mas/apps/web/releases/r/mas.json")
    assert shared["helpers"].on_deploy(shared["a_db"].get_app("web"), "/srv/mas/apps/web/releases/r",
                                       ReleaseLog(tmp_path / "other")) == {}


def test_a_token_turns_helpers_on_and_off_and_never_sees_the_secret(shared):
    env, _ = shared["deploy"]()
    a, db = shared["a"], shared["a_db"]
    uid = db.get_user("admin")["id"]
    heads = {}
    for scope in ("read", "write"):
        value = auth.new_api_token()
        db.create_api_token(scope, auth.hash_token(value), uid, scope, None)
        heads[scope] = {"Authorization": f"Bearer {value}"}
    a.cookies.clear()
    r = a.get("/api/apps/web/helpers", headers=heads["read"])
    assert r.status_code == 200 and env["MAS_HELPER_TOKEN"] not in r.text
    assert a.put("/api/apps/web/helpers", json={"enabled": False}, headers=heads["read"]).status_code == 403
    assert a.put("/api/apps/web/helpers", json={"enabled": False}, headers=heads["write"]).json()["enabled"] is False
    assert a.get("/api/apps/none/helpers", headers=heads["read"]).status_code == 404
