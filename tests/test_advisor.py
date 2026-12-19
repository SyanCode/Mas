"""The advisor: proposals read from the AI's answer, kept once, nothing sent but statuses."""

from __future__ import annotations

import io
import json

import pytest
import server
from fastapi.testclient import TestClient

from mas import ai, auth
from mas.advisor import Advisor, AdvisorError, fingerprint, parse_proposals
from mas.ai import AiPool
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost

PASSWORD = "correct horse battery"
API = "sk-ant-api03-" + "b" * 40


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def answer(text: str):
    return Resp(json.dumps({"content": [{"type": "text", "text": text}]}).encode())


GOOD = json.dumps({"proposals": [
    {"severity": "warning", "title": "Add a cookie banner", "detail": "Trackers load before consent.", "target": "shop"},
    {"severity": "bogus", "title": "Cap shop memory", "detail": "Shop uses 900 MB.", "target": "shop"},
    {"severity": "info", "title": "", "detail": "dropped: no title"},
]})


@pytest.fixture
def adv(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    pool = AiPool(host, Config(), db)
    return Advisor(db, pool, lambda: {"services": []}), pool, db


def test_parse_drops_bad_proposals():
    out = parse_proposals("Sure!\n" + GOOD + "\nbye")
    assert [p["title"] for p in out] == ["Add a cookie banner", "Cap shop memory"]
    assert out[1]["severity"] == "info"
    with pytest.raises(AdvisorError):
        parse_proposals("no json here")
    assert parse_proposals('{"proposals": []}') == []


def test_run_keeps_proposals_once(adv):
    a, pool, db = adv
    with pytest.raises(AdvisorError, match="connect an AI account"):
        a.run()
    pool.add("Pro", "anthropic", API)
    pool.opener = lambda req, timeout: answer(GOOD)
    assert a.run() == {"added": 2}
    for row in db.list_suggestions():
        db.set_suggestion_status(row["id"], "dismissed")
    db.set_setting("advisor_last_run", "0")
    assert a.run() == {"added": 0}  # dismissed proposals do not come back
    assert len(db.list_suggestions("dismissed")) == 2


def test_errors_are_remembered(adv):
    a, pool, db = adv
    pool.add("Pro", "anthropic", API)
    pool.opener = lambda req, timeout: answer("not json")
    with pytest.raises(AdvisorError):
        a.run()
    assert "could not be read" in a.settings()["error"]


def test_tick_follows_the_interval(adv):
    a, pool, db = adv
    calls = []
    pool.opener = lambda req, timeout: calls.append(1) or answer(GOOD)
    a.tick()
    assert not calls  # no account
    pool.add("Pro", "anthropic", API)
    a.configure("off")
    a.tick()
    assert not calls
    a.configure("daily")
    a.tick()
    a.tick()  # just ran: not again
    assert len(calls) == 1


def test_fingerprint_ignores_case_and_punctuation():
    assert fingerprint("Turn ON swap!", "Shop") == fingerprint("turn on swap", "shop")


@pytest.fixture
def env(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(host, Config(cookie_secure=False), db, background=False)
    with TestClient(app) as client:
        r = client.post("/api/login", json={"username": "admin", "password": PASSWORD})
        yield client, {"X-CSRF-Token": r.json()["csrf"]}, db


def test_routes(env):
    client, csrf, db = env
    assert client.get("/api/advisor").json()["connected"] is False
    body = {"provider": "anthropic", "secret": API, "name": "Pro"}
    assert client.post("/api/ai/accounts", headers=csrf, json={**body, "password": "wrong"}).status_code == 403
    r = client.post("/api/ai/accounts", headers=csrf, json={**body, "password": PASSWORD})
    assert r.status_code == 200 and API not in r.text and r.json()["accounts"][0]["hint"] == "…bbbb"
    assert client.get("/api/advisor").json()["connected"] is True
    assert client.put("/api/advisor", headers=csrf, json={"interval": "hourly"}).status_code == 400
    sent = []
    client.app.state.pool.opener = lambda req, timeout: sent.append(req.data) or answer(GOOD)
    out = client.post("/api/advisor/run", headers=csrf).json()
    assert out["added"] == 2 and len(out["suggestions"]) == 2
    payload = json.loads(json.loads(sent[0])["messages"][0]["content"][0]["text"])  # one cached text block
    assert set(payload) == {"version", "services", "health_checks", "apps"}
    sid = out["suggestions"][0]["id"]
    assert client.put(f"/api/advisor/suggestions/{sid}", headers=csrf, json={"status": "done"}).json()["ok"]
    assert client.put(f"/api/advisor/suggestions/{sid}", headers=csrf, json={"status": "x"}).status_code == 400
    assert client.put("/api/advisor/suggestions/999", headers=csrf, json={"status": "done"}).status_code == 404


def test_api_tokens_cannot_reach_the_ai_routes():
    for path in ("/api/advisor", "/api/advisor/run", "/api/ai/accounts", "/api/robot/runs"):
        assert not auth.api_token_allowed(path)


def test_claude_login_routes(env):
    from pathlib import Path
    client, csrf, db = env
    client.app.state.claude_login.override = str(Path(__file__).parent / "fixtures" / "fake_claude.py")
    assert client.get("/api/ai/claude-login").json()["installed"] is True
    assert client.post("/api/ai/claude-login/start", headers=csrf, json={"password": "wrong"}).status_code == 403
    url = client.post("/api/ai/claude-login/start", headers=csrf, json={"password": PASSWORD}).json()["url"]
    assert url.startswith("https://claude.ai/")
    assert client.post("/api/ai/claude-login/code", headers=csrf, json={"code": "nope-nope"}).status_code == 409
    client.post("/api/ai/claude-login/start", headers=csrf, json={"password": PASSWORD})
    r = client.post("/api/ai/claude-login/code", headers=csrf, json={"code": "GOOD-CODE#1234", "name": "Claude Pro"})
    assert r.status_code == 200 and r.json()["accounts"][0]["kind"] == "claude-code" and "sk-ant-oat" not in r.text
    home = Path(client.app.state.claude_login.home)
    assert not [p for p in home.rglob("*")]  # the login's home is thrown away with it
    assert not auth.api_token_allowed("/api/ai/claude-login/start")


def test_robot_routes_start_a_run_and_answer(env):
    import time
    client, csrf, db = env
    client.post("/api/ai/accounts", headers=csrf, json={"provider": "anthropic", "secret": API, "name": "Pro", "password": PASSWORD})
    client.app.state.pool.opener = lambda req, timeout: answer("All good, nothing to change.")
    assert client.post("/api/robot/runs", headers=csrf, json={"goal": "x", "app_id": "", "autonomy": "auto"}).status_code == 409  # too short
    r = client.post("/api/robot/runs", headers=csrf, json={"goal": "seo", "app_id": "", "autonomy": "auto"})
    assert r.status_code == 200, r.text
    run_id = r.json()["id"]
    for _ in range(100):
        run = client.get(f"/api/robot/runs/{run_id}").json()
        if run["status"] not in ("running", "waiting"):
            break
        time.sleep(0.05)
    assert run["status"] == "done" and run["summary"] == "All good, nothing to change."
    assert client.post(f"/api/robot/runs/{run_id}/stop", headers=csrf).status_code == 409  # already over
    assert client.post(f"/api/robot/runs/{run_id}/decision", headers=csrf, json={"approve": True}).status_code == 409


def test_the_active_run_is_found_again(env):
    import time
    client, csrf, db = env
    assert client.get("/api/robot/active").json() is None
    client.post("/api/ai/accounts", headers=csrf, json={"provider": "anthropic", "secret": API, "name": "Pro", "password": PASSWORD})

    def slow(req, timeout):
        time.sleep(0.4)
        return answer("done")
    client.app.state.pool.opener = slow
    run_id = client.post("/api/robot/runs", headers=csrf, json={"goal": "seo", "app_id": "", "autonomy": "auto"}).json()["id"]
    active = client.get("/api/robot/active").json()
    assert active["id"] == run_id and active["status"] == "running" and active["goal"]
    for _ in range(100):
        if client.get("/api/robot/active").json() is None:
            break
        time.sleep(0.05)
    assert client.get("/api/robot/active").json() is None


def test_monthly_token_cap_counts_every_ai_use_and_stops_it(env):
    client, csrf, db = env
    client.post("/api/ai/accounts", headers=csrf, json={"provider": "anthropic", "secret": API, "name": "Pro", "password": PASSWORD})
    pool = client.app.state.pool
    pool.opener = lambda req, timeout: Resp(json.dumps({"content": [{"type": "text", "text": GOOD}],
                                                        "usage": {"input_tokens": 300, "output_tokens": 40}}).encode())
    assert client.post("/api/advisor/run", headers=csrf).status_code == 200
    budget = client.get("/api/robot").json()["budget"]
    assert budget["cap"] == 0 and budget["by_source"]["advisor"]["calls"] == 1 and budget["weighted"] == 340
    # cache reads count for a tenth
    pool._record("robot", {"input": 10, "cache_write": 0, "cache_read": 1000, "output": 5})
    assert pool.month_usage()["weighted"] == budget["weighted"] + 115
    # a cap under what is spent: nothing more is sent, the robot does not start
    assert client.put("/api/robot", headers=csrf, json={"monthly_cap": -1}).status_code == 422
    r = client.put("/api/robot", headers=csrf, json={"monthly_cap": 50})
    assert r.status_code == 200 and r.json()["budget"]["cap"] == 50
    refused = client.post("/api/robot/runs", headers=csrf, json={"goal": "seo", "app_id": "", "autonomy": "auto"})
    assert refused.status_code == 409 and "monthly token cap" in refused.json()["detail"]
    sent = []
    pool.opener = lambda req, timeout: sent.append(req) or answer(GOOD)
    with pytest.raises(ai.BudgetReached):
        pool.ask("s", [{"role": "user", "content": "x"}])
    assert sent == []
    assert client.put("/api/robot", headers=csrf, json={"monthly_cap": 0}).json()["budget"]["cap"] == 0
    assert client.post("/api/robot/runs", headers=csrf, json={"goal": "seo", "app_id": "", "autonomy": "read"}).status_code == 200
    assert not auth.api_token_allowed("/api/robot")  # a token never changes the cap
    assert "robot-settings" in [h["action"] for h in db.history(limit=20)]


def test_economy_mode_route(env):
    client, csrf, db = env
    assert client.get("/api/resources/auto").json() == {"enabled": False, "shrink": False}
    assert client.put("/api/resources/auto", json={"enabled": True}).status_code == 403  # no CSRF token
    assert client.put("/api/resources/auto", headers=csrf, json={"enabled": True}).json() == {"enabled": True, "shrink": False}
    assert db.get_setting("resources_auto") == "1" and client.app.state.resources.auto_enabled()
    assert "resources-auto" in [h["action"] for h in db.history(limit=5)]


def test_economy_shrink_and_container_limit_routes(env):
    client, csrf, db = env
    r = client.put("/api/resources/auto", headers=csrf, json={"enabled": True, "shrink": True}).json()
    assert r == {"enabled": True, "shrink": True} and db.get_setting("resources_auto_shrink") == "1"
    assert client.put("/api/resources/auto", headers=csrf, json={"enabled": True}).json()["shrink"] is True  # kept
    assert client.put("/api/containers/nope/memory", headers=csrf, json={"memory_mb": 512}).status_code == 404
    assert client.put("/api/containers/nope/memory", headers=csrf, json={"memory_mb": 10}).status_code == 422


def test_refine_route(env):
    client, csrf, db = env
    client.post("/api/ai/accounts", headers=csrf, json={"provider": "anthropic", "secret": API, "name": "Pro", "password": PASSWORD})
    goal = {"ready": False, "goal": "SEO of the site.", "why": "which page?",
            "questions": [{"question": "Which pages?", "options": ["Home", "All"]}]}
    client.app.state.pool.opener = lambda req, timeout: answer(json.dumps(goal))
    r = client.post("/api/robot/refine", headers=csrf, json={"goal": "seo please"})
    assert r.status_code == 200 and r.json()["questions"][0]["options"] == ["Home", "All"]
    assert client.post("/api/robot/refine", headers=csrf, json={"goal": "seo please", "app_id": "nope"}).status_code == 404
    client.app.state.pool.opener = lambda req, timeout: answer("no json here")
    assert client.post("/api/robot/refine", headers=csrf, json={"goal": "seo please"}).status_code == 409
    assert client.get("/api/robot").json()["refine"] is True
    assert client.put("/api/robot", headers=csrf, json={"refine": False}).json()["refine"] is False
    assert client.get("/api/robot").json()["refine"] is False
    assert not auth.api_token_allowed("/api/robot/refine")
