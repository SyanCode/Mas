"""Scheduled jobs of an app: cron schedules, one run at a time, as the app's user with its variables."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.deploy import Deployer, app_paths
from mas.envcrypt import encrypt_env, load_fernet
from mas.jobs import JobError, Jobs, check_job, next_run, parse_schedule
from tests.fixtures import server
from mas.host import FixtureHost

PASSWORD = "correct horse battery"


def at(year, month, day, hour, minute):
    return time.localtime(time.mktime((year, month, day, hour, minute, 0, 0, 0, -1)))


def test_schedules_read_like_cron():
    nightly = parse_schedule("30 3 * * *")
    assert nightly.matches(at(2026, 12, 19, 3, 30)) and not nightly.matches(at(2026, 12, 19, 3, 31))
    every10 = parse_schedule("*/10 8-18 * * 1-5")
    assert every10.matches(at(2026, 12, 18, 9, 20))  # a Friday
    assert not every10.matches(at(2026, 12, 19, 9, 20))  # Saturday
    assert not every10.matches(at(2026, 12, 18, 19, 0))
    assert parse_schedule("@hourly").matches(at(2026, 1, 1, 5, 0))
    sunday = parse_schedule("0 0 * * 7")
    assert sunday.matches(at(2026, 12, 20, 0, 0))  # 7 is Sunday too
    either = parse_schedule("0 12 1 * 1")  # cron: day of month OR day of week when both are set
    assert either.matches(at(2026, 12, 1, 12, 0)) and either.matches(at(2026, 12, 7, 12, 0))
    assert not either.matches(at(2026, 12, 8, 12, 0))
    for bad in ("", "* * * *", "61 * * * *", "* 24 * * *", "*/0 * * * *", "a * * * *", "5-1 * * * *", "@never"):
        with pytest.raises(JobError):
            parse_schedule(bad)


def test_the_next_run():
    now = time.mktime((2026, 12, 19, 10, 0, 30, 0, 0, -1))
    assert time.localtime(next_run(parse_schedule("15 * * * *"), now))[3:5] == (10, 15)
    assert time.localtime(next_run(parse_schedule("0 3 * * *"), now))[2:5] == (20, 3, 0)
    assert time.localtime(next_run(parse_schedule("0 0 1 1 *"), now))[:3] == (2027, 1, 1)
    assert next_run(parse_schedule("0 0 31 2 *"), now) is None  # never


def test_a_job_is_one_line():
    ok = check_job({"name": "Clean", "schedule": "@daily", "command": "npm run clean"})
    assert ok["enabled"] and ok["timeout_min"] == 30 and len(ok["id"]) == 8
    for bad in ({"name": "x", "schedule": "@daily", "command": "a\nb"},
                {"name": "", "schedule": "@daily", "command": "a"},
                {"name": "x", "schedule": "nope", "command": "a"},
                {"name": "x", "schedule": "@daily", "command": "a", "timeout_min": 0},
                {"name": "x", "schedule": "@daily", "command": "a", "timeout_min": True}):
        with pytest.raises(JobError):
            check_job(bad)


def test_the_clock_runs_each_job_once_and_never_twice_at_a_time(tmp_path):
    db = Database(tmp_path / "mas.db")
    release = threading.Event()
    calls, failures = [], []

    def run_one(app, job, on_line, timeout):
        calls.append(job["name"])
        on_line("token=sk_live_abcdefghijklmnop1234")
        if job["name"] == "slow":
            release.wait(5)
        return 0 if job["name"] != "broken" else 2

    jobs = Jobs(db, run_one, on_failure=lambda app, job, run: failures.append(run))
    app = {"id": "web", "mode": "managed"}
    jobs.set_jobs("web", [{"name": "slow", "schedule": "* * * * *", "command": "sleep 100"},
                          {"name": "broken", "schedule": "* * * * *", "command": "false"},
                          {"name": "off", "schedule": "* * * * *", "command": "true", "enabled": False}], "admin")
    t0 = time.mktime((2026, 12, 19, 10, 0, 5, 0, 0, -1))
    assert sorted(jobs.tick([app], t0)) == ["web/broken", "web/slow"]
    assert jobs.tick([app], t0 + 20) == []  # the same minute
    time.sleep(0.2)
    assert jobs.tick([app], t0 + 60) == ["web/broken"]  # slow is still going: skipped, and said so
    release.set()
    for _ in range(50):
        if not jobs.running:
            break
        time.sleep(0.05)
    runs = jobs.runs("web")
    assert any(r.get("skipped") and r["name"] == "slow" for r in runs)
    assert all("sk_live" not in r["output"] for r in runs)  # secrets in the output are hidden
    assert len(failures) == 2 and failures[0]["exit_code"] == 2
    assert calls.count("slow") == 1 and "off" not in calls
    # a copy on another server and an adopted folder have no jobs here
    assert jobs.tick([{"id": "web", "mode": "managed", "replica_of": "a"}], t0 + 120) == []


def test_a_job_runs_as_the_app_in_its_release(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    config = Config(secret_key_path="/etc/mas/secret.key", apps_dir="/srv/mas/apps")
    deployer = Deployer(host, config, db, lambda: None)
    fernet = load_fernet(host, config.secret_key_path)
    db.create_app("web", name="web", repo="acme/web", branch="main", type="node", port=7100, mode="managed",
                  env=encrypt_env(fernet, {"API_KEY": "s3cr3t-value-123", "MODE": "production"}))
    app = db.get_app("web")
    lines = []
    assert deployer.run_job(app, {"name": "x", "command": "echo hi"}, lines.append, 60) is None
    assert "no live release" in lines[0]
    paths = app_paths(config, "web")
    host.write_text(f"{paths.current}/package.json", "{}")
    rid = db.create_release("web", "manual", "admin")
    db.update_app("web", current_release=rid)
    seen = []
    host.stream_hooks.append(lambda argv, cwd, env: seen.append((argv, cwd, env)))
    host._commands["runuser -u mas-web -- sh -c *"] = {"output": "API_KEY=s3cr3t-value-123 MODE=production\n"}
    lines.clear()
    assert deployer.run_job(db.get_app("web"), {"name": "report", "command": "env"}, lines.append, 60) == 0
    argv, cwd, env = seen[-1]
    assert argv == ["runuser", "-u", "mas-web", "--", "sh", "-c", "env"] and cwd == paths.current
    assert env["API_KEY"] == "s3cr3t-value-123" and env["PORT"] == "7100" and env["MAS_JOB"] == "report"
    assert lines == ["API_KEY=*** MODE=production"]


def test_the_dashboard_sets_lists_and_runs_jobs(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(host, Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key"), db, background=False)
    client = TestClient(app)
    h = {"X-CSRF-Token": client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]}
    db.create_app("web", name="web", repo="acme/web", branch="main", type="node", port=7100, mode="managed")
    started = []
    app.state.jobs.run_one = lambda a, job, on_line, timeout: started.append(job["name"]) or 0

    r = client.put("/api/apps/web/jobs", json={"jobs": [{"name": "Nightly report", "schedule": "0 3 * * *",
                                                         "command": "npm run report"}]}, headers=h)
    assert r.status_code == 200, r.text
    job = r.json()["jobs"][0]
    assert job["next_at"] and job["enabled"] and job["running_since"] is None
    assert client.put("/api/apps/web/jobs", json={"jobs": [{"name": "x", "schedule": "0 3 * * *",
                                                            "command": "a\nb"}]}, headers=h).status_code == 400
    assert client.post(f"/api/apps/web/jobs/{job['id']}/run", headers=h).json()["started"] == "Nightly report"
    for _ in range(50):
        if client.get("/api/apps/web/jobs").json()["runs"]:
            break
        time.sleep(0.05)
    runs = client.get("/api/apps/web/jobs").json()["runs"]
    assert started == ["Nightly report"] and runs[0]["ok"] and runs[0]["trigger"] == "manual"
    assert client.post("/api/apps/web/jobs/zzzzzzzz/run", headers=h).status_code == 400
    with db.tx() as c:
        assert c.execute("SELECT count(*) FROM audit_log WHERE action IN ('jobs', 'job-run')").fetchone()[0] == 2
    # the app goes: so do its jobs (an app created later under the same name does not inherit them)
    db.delete_app("web")
    assert db.get_setting("jobs:web") is None and db.get_setting("jobs:runs:web") is None


def test_the_cli_lists_and_runs(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from mas import cli
    from mas.jobs import Jobs as RealJobs
    db_path = tmp_path / "mas.db"
    db = Database(db_path)
    db.create_app("web", name="web", repo="acme/web", branch="main", type="node", port=7100, mode="managed")
    RealJobs(db, None).set_jobs("web", [{"name": "report", "schedule": "@daily", "command": "echo done"}], "admin")
    root = server.build(tmp_path / "srv")
    runner = CliRunner()
    out = runner.invoke(cli.app, ["--fixture", str(root), "--db", str(db_path), "jobs", "web"])
    assert out.exit_code == 0 and "report" in out.output and "never run" in out.output, out.output
    monkeypatch.setattr(Deployer, "run_job", lambda self, app, job, on_line, timeout: on_line("done") or 0)
    out = runner.invoke(cli.app, ["--fixture", str(root), "--db", str(db_path), "jobs", "web", "--run", "report"])
    assert out.exit_code == 0 and "done" in out.output, out.output
    assert Database(db_path).get_setting("jobs:runs:web")


def test_a_job_failing_again_and_again_is_on_the_health_page(tmp_path):
    from mas.health import check_jobs
    db = Database(tmp_path / "mas.db")
    db.create_app("web", name="web", repo="acme/web", branch="main", type="node", port=7100, mode="managed")
    codes = iter([1, 1, 0, 1, 1, 1])
    jobs = Jobs(db, lambda app, job, on_line, timeout: on_line("boom: no such table") or next(codes))
    job = jobs.set_jobs("web", [{"name": "sync", "schedule": "@hourly", "command": "npm run sync"}], "admin")[0]
    app = db.get_app("web")
    for n in range(6):
        jobs._run(app, job, "schedule")
        if n == 2:
            assert check_jobs(db) == []  # one success among the last three
    found = check_jobs(db)
    assert len(found) == 1 and found[0].level == "error" and "boom" in found[0].detail and found[0].target == "web"
    jobs.set_jobs("web", [{**job, "enabled": False}], "admin")
    assert check_jobs(db) == []  # paused: nobody expects it to run


def test_a_late_tick_starts_the_jobs_of_the_minutes_it_missed(tmp_path):
    db = Database(tmp_path / "mas.db")
    calls = []
    jobs = Jobs(db, lambda app, job, on_line, timeout: calls.append(job["name"]) or 0)
    app = {"id": "web", "mode": "managed"}
    jobs.set_jobs("web", [{"name": "at-1001", "schedule": "1 10 * * *", "command": "true"},
                          {"name": "every-2", "schedule": "*/2 * * * *", "command": "true"}], "admin")
    t0 = time.mktime((2026, 12, 19, 10, 0, 5, 0, 0, -1))
    assert jobs.tick([app], t0) == ["web/every-2"]
    # the next call comes three minutes late: 10:01 and 10:02 are handled now, every job once
    assert sorted(jobs.tick([app], t0 + 180)) == ["web/at-1001", "web/every-2"]
    assert jobs.tick([app], t0 + 190) == []
    for _ in range(50):
        if not jobs.running:
            break
        time.sleep(0.05)
    # a gap of hours (Mas was stopped) does not replay what it missed: only the current minute
    assert jobs.tick([app], t0 + 3 * 3600 + 60) == []  # 13:01: neither job is due
    # the clock set back a long way: the schedule starts over from the new time
    assert jobs.tick([app], t0 - 86400 + 120) == []
    assert jobs.tick([app], t0 - 86400 + 120 + 60) == []  # 10:03 yesterday: nothing due
    assert sorted(jobs.tick([app], t0 - 86400 + 120 + 120)) == ["web/every-2"]


def test_read_only_accounts_see_no_key_in_a_job(tmp_path):
    from mas.api import VIEWER_ROLE
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    db.create_user("watcher", auth.hash_password(PASSWORD), role=VIEWER_ROLE)
    app = create_app(host, Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key"), db, background=False)
    db.create_app("web", name="web", repo="acme/web", branch="main", type="node", port=7100, mode="managed")
    command = 'curl -H "Authorization: Bearer abcdef0123456789abcdef" https://api.example.com/ping'
    app.state.jobs.set_jobs("web", [{"name": "ping", "schedule": "@hourly", "command": command}], "admin")
    admin, viewer = TestClient(app), TestClient(app)
    admin.post("/api/login", json={"username": "admin", "password": PASSWORD})
    viewer.post("/api/login", json={"username": "watcher", "password": PASSWORD})
    assert admin.get("/api/apps/web/jobs").json()["jobs"][0]["command"] == command  # the owner edits it
    seen = viewer.get("/api/apps/web/jobs").json()["jobs"][0]["command"]
    assert "abcdef0123456789abcdef" not in seen and "api.example.com" in seen
