"""Backups of the ready-made services: real tar archives in a temporary folder, Docker simulated."""

from __future__ import annotations

import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import Host
from mas.stack_backups import BackupError

PASSWORD = "correct horse battery"


@pytest.fixture
def env(tmp_path):
    host = Host(tmp_path / "root")  # real files and a real tar, under a temporary root
    db = Database(tmp_path / "var" / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(host, Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key"), db, background=False)
    stacks, backups = app.state.stacks, app.state.stack_backups
    calls: list[list[str]] = []
    state = {"running": True}
    stacks.compose = lambda a, args, rlog=None, timeout=900: calls.append(args) or ""
    backups._running = lambda a: state["running"]
    db.create_app("mc", name="Minecraft server (Java)", repo="", branch="", type="unknown", mode="stack",
                  stack='{"template": "minecraft", "options": {}, "ports": {"game": 25565}}')
    host.makedirs("/srv/mas/stacks/mc/data/world")
    host.write_text("/srv/mas/stacks/mc/data/world/level.dat", "day 1")
    client = TestClient(app)
    csrf = client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]
    return client, host, db, backups, calls, state, {"X-CSRF-Token": csrf}


def test_backup_stops_copies_and_restarts(env):
    client, host, db, backups, calls, state, h = env
    name = backups.backup("mc")
    assert calls == [["stop"], ["start"]]  # a consistent copy: nothing writes meanwhile
    assert (backups.dir("mc") / name).stat().st_size > 0
    calls.clear()
    state["running"] = False
    time.sleep(1.1)  # names are per second
    backups.backup("mc")
    assert calls == []  # a stopped service stays stopped
    assert [b["name"] for b in backups.list("mc")][1] == name  # newest first

    backups.keep = 2
    time.sleep(1.1)
    backups.backup("mc")
    assert len(backups.list("mc")) == 2  # the oldest goes

    host.remove("/srv/mas/stacks/mc/data")
    with pytest.raises(BackupError, match="no data yet"):
        backups.backup("mc")


def test_restore_keeps_the_current_data_aside(env):
    client, host, db, backups, calls, state, h = env
    name = backups.backup("mc")
    host.write_text("/srv/mas/stacks/mc/data/world/level.dat", "day 2, griefed")
    calls.clear()
    out = backups.restore("mc", name)
    assert host.read_text("/srv/mas/stacks/mc/data/world/level.dat") == "day 1"
    assert host.read_text("/srv/mas/stacks/mc/data.before-restore/world/level.dat") == "day 2, griefed"
    assert calls == [["stop"], ["up", "-d", "--force-recreate"]] and "data.before-restore" in out

    # a second restore never deletes the first copy: it is renamed with its date
    host.write_text("/srv/mas/stacks/mc/data/world/level.dat", "day 3")
    backups.restore("mc", name)
    assert host.read_text("/srv/mas/stacks/mc/data.before-restore/world/level.dat") == "day 3"
    older = [p for p in host.real("/srv/mas/stacks/mc").iterdir() if p.name.startswith("data.before-restore-")]
    assert len(older) == 1 and (older[0] / "world/level.dat").read_text() == "day 2, griefed"
    backups.restore("mc", name)
    assert len([p for p in host.real("/srv/mas/stacks/mc").iterdir() if p.name.startswith("data.before-restore")]) == 3

    for bad in ("../../etc/passwd", "other-20260101-000000.tar.gz", "mc-20260101-000000.tar.gz"):
        with pytest.raises(BackupError, match="unknown backup"):
            backups.restore("mc", bad)

    # a broken archive: nothing lost, the data is put back as it was
    broken = backups.dir("mc") / "mc-20200101-000000.tar.gz"
    broken.write_bytes(b"not a tar archive")
    with pytest.raises(BackupError):
        backups.restore("mc", broken.name)
    assert host.read_text("/srv/mas/stacks/mc/data/world/level.dat") == "day 1"


def test_nightly_backup(env):
    client, host, db, backups, calls, state, h = env
    assert backups.auto_backup(datetime(2026, 10, 21, 14, 0)) == []  # not at night
    assert backups.auto_backup(datetime(2026, 10, 21, 3, 30)) == []  # never deployed
    db.update_app("mc", current_release=db.create_release("mc", "create", "admin"))
    assert len(backups.auto_backup(datetime(2026, 10, 21, 3, 30))) == 1
    assert backups.auto_backup(datetime(2026, 10, 21, 4, 30)) == []  # once a night
    time.sleep(1.1)
    assert len(backups.auto_backup(datetime(2026, 10, 22, 3, 5))) == 1
    assert any(e["action"] == "stack-backup" and e["detail"] == "nightly" for e in db.history(None, 20))


def test_backups_from_the_dashboard(env):
    client, host, db, backups, calls, state, h = env

    def wait_job() -> dict:
        for _ in range(200):
            job = client.get("/api/apps/mc/stack/backups").json()["job"]
            if job and not job["running"]:
                return job
            time.sleep(0.05)
        raise AssertionError("the job never ended")

    r = client.post("/api/apps/mc/stack/backups", headers=h)
    assert r.status_code == 200 and r.json()["job"]["op"] == "backup"
    job = wait_job()
    assert job["error"] is None
    listed = client.get("/api/apps/mc/stack/backups").json()
    assert listed["backups"][0]["name"] == job["result"] and listed["keep"] == 7

    host.write_text("/srv/mas/stacks/mc/data/world/level.dat", "changed")
    r = client.post(f"/api/apps/mc/stack/backups/{job['result']}/restore", headers=h)
    assert r.status_code == 200
    assert wait_job()["error"] is None
    assert host.read_text("/srv/mas/stacks/mc/data/world/level.dat") == "day 1"
    assert client.post("/api/apps/mc/stack/backups/nope/restore", headers=h).status_code == 400
    assert client.get("/api/apps/web/stack/backups").status_code == 404
    assert any(e["action"] == "stack-restore" and e["ok"] for e in db.history(None, 20))


def test_nightly_backups_leave_the_server(env):
    client, host, db, backups, calls, state, h = env
    sent = []

    class Off:
        def upload(self, path):
            sent.append(path)
    assert client.app.state.stack_backups.offsite is not None  # Mas wires its remote storage in
    backups.offsite = Off()
    db.update_app("mc", current_release=db.create_release("mc", "create", "admin"))
    done = backups.auto_backup(datetime(2026, 11, 24, 3, 30))
    assert len(done) == 1 and [p.name for p in sent] == done and sent[0].is_file()


def test_a_backup_is_read_back_without_touching_the_service(env):
    import io
    import tarfile

    from mas.health import check_backups
    client, host, db, backups, calls, state, h = env
    name = backups.backup("mc")
    calls.clear()
    check = backups.verify("mc", name)
    assert check["ok"] and check["files"] == 1 and check["bytes"] == len("day 1") and calls == []  # never stopped
    assert backups.list("mc")[0]["check"]["ok"] is True
    assert not [c for c in check_backups(db) if "cannot be restored" in c.title]

    # a truncated archive (a full disk, a bad sector): found, and Health says so
    archive = backups.dir("mc") / name
    archive.write_bytes(archive.read_bytes()[:-30])
    check = backups.verify("mc", name)
    assert not check["ok"] and "cut short" in check["error"]
    found = [c for c in check_backups(db) if "cannot be restored" in c.title]
    assert found and found[0].level == "error" and name in found[0].detail

    # an archive with something outside data/ is not one of ours
    odd = backups.dir("mc") / "mc-20200101-000000.tar.gz"
    with tarfile.open(odd, "w:gz") as tar:
        info = tarfile.TarInfo("../etc/cron.d/x")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"hi"))
    assert "unexpected entry" in backups.verify("mc", odd.name)["error"]
    for bad in ("../../etc/passwd", "other-20260101-000000.tar.gz"):
        with pytest.raises(BackupError, match="unknown backup"):
            backups.verify("mc", bad)
    # each backup keeps its own result; Health looks at the newest one checked
    listed = {b["name"]: b["check"] for b in backups.list("mc")}
    assert listed[name]["ok"] is False and listed[odd.name]["ok"] is False
    time.sleep(1.1)
    newer = backups.backup("mc")
    assert backups.verify("mc", newer)["ok"]
    assert not [c for c in check_backups(db) if "cannot be restored" in c.title]  # the newest one is fine
    assert {b["name"]: b["check"] for b in backups.list("mc")}[name]["ok"] is False  # still shown on its line


def test_backups_are_checked_from_the_dashboard_and_every_night(env):
    client, host, db, backups, calls, state, h = env
    db.update_app("mc", current_release=db.create_release("mc", "create", "admin"))
    [name] = backups.auto_backup(datetime(2026, 10, 21, 3, 30))
    assert backups.checks()["mc"][name]["ok"]  # read back right away

    r = client.post(f"/api/apps/mc/stack/backups/{name}/verify", headers=h)
    assert r.status_code == 200 and r.json()["job"]["op"] == "verify"
    for _ in range(200):
        job = client.get("/api/apps/mc/stack/backups").json()["job"]
        if not job["running"]:
            break
        time.sleep(0.05)
    assert job["error"] is None and "1 files" in job["result"]
    assert client.post("/api/apps/mc/stack/backups/nope/verify", headers=h).status_code == 400


def test_a_new_service_with_the_name_of_a_removed_one_does_not_get_its_backups(env, monkeypatch):
    client, host, db, backups, calls, state, h = env
    name = backups.backup("mc")
    assert [b["name"] for b in backups.list("mc")] == [name]

    created = []
    monkeypatch.setattr(client.app.state.stacks, "create", lambda *a, **k: created.append(a) or {"id": a[1]})
    # the service still exists: its backups stay where they are
    client.post("/api/stacks", json={"template": "custom", "id": "mc", "options": {"image": "nginx:alpine"}}, headers=h)
    assert [b["name"] for b in backups.list("mc")] == [name]
    db.delete_app("mc")
    r = client.post("/api/stacks", json={"template": "custom", "id": "mc", "options": {"image": "nginx:alpine"}}, headers=h)
    assert r.status_code == 200, r.text
    assert backups.list("mc") == []  # the new service sees none of the old data
    aside = list(backups.root.glob("mc.removed-*"))
    assert len(aside) == 1 and (aside[0] / name).exists()  # nothing deleted


def test_a_copy_cut_short_is_never_listed(env):
    client, host, db, backups, calls, state, h = env
    target = backups.dir("mc")
    target.mkdir(parents=True, exist_ok=True)
    (target / ".mc-20200101-000000.tar.gz.partial").write_bytes(b"half")  # Mas restarted in the middle

    def failing(argv):
        open(argv[2], "wb").write(b"half a copy")  # tar wrote some, then the disk was full
        raise BackupError("tar failed: No space left on device")

    real = backups._tar
    backups._tar = failing
    with pytest.raises(BackupError):
        backups.backup("mc")
    assert list(target.iterdir()) == [] and backups.list("mc") == []
    assert calls == [["stop"], ["start"]]  # the service is started again all the same
    backups._tar = real
    name = backups.backup("mc")
    assert [p.name for p in target.iterdir()] == [name]


def test_owners_are_kept_by_number(env):
    """A container's users (postgres 999, vmail 5000) are not this server's: tar keeps and restores their uids."""
    import os
    client, host, db, backups, calls, state, h = env
    level = host.real("/srv/mas/stacks/mc/data/world/level.dat")
    if os.geteuid() == 0:
        os.chown(level, 4242, 4243)
    seen = []
    real = backups._tar
    backups._tar = lambda argv: seen.append(argv) or real(argv)
    name = backups.backup("mc")
    backups.restore("mc", name)
    assert all("--numeric-owner" in argv for argv in seen) and len(seen) == 2
    if os.geteuid() == 0:
        st = os.stat(level)
        assert (st.st_uid, st.st_gid) == (4242, 4243)


def test_a_restore_reads_the_archive_whole_before_stopping_anything(env, tmp_path):
    """An archive with a link then an entry through it would make tar, as root, write wherever the link points."""
    import io
    import tarfile
    client, host, db, backups, calls, state, h = env
    target = tmp_path / "outside"
    target.mkdir()
    backups.dir("mc").mkdir(parents=True, exist_ok=True)
    evil = backups.dir("mc") / "mc-20200101-000000.tar.gz"
    with tarfile.open(evil, "w:gz") as tar:
        link = tarfile.TarInfo("data/out")
        link.type, link.linkname = tarfile.SYMTYPE, str(target)
        tar.addfile(link)
        info = tarfile.TarInfo("data/out/planted")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"hi"))
    calls.clear()
    with pytest.raises(BackupError, match="cannot be restored"):
        backups.restore("mc", evil.name)
    assert calls == [] and not (target / "planted").exists()  # never stopped, nothing written
    assert host.read_text("/srv/mas/stacks/mc/data/world/level.dat") == "day 1"


def test_a_service_that_does_not_stop_is_not_restored(env):
    from mas.stacks import StackError

    client, host, db, backups, calls, state, h = env
    name = backups.backup("mc")
    host.write_text("/srv/mas/stacks/mc/data/world/level.dat", "day 2")

    def compose(a, args, rlog=None, timeout=900):
        if args == ["stop"]:
            raise StackError("docker is not answering")
        return ""
    backups.stacks.compose = compose
    with pytest.raises(BackupError, match="could not be stopped: nothing was changed"):
        backups.restore("mc", name)
    assert host.read_text("/srv/mas/stacks/mc/data/world/level.dat") == "day 2"
    assert not host.exists("/srv/mas/stacks/mc/data.before-restore")


def test_a_copy_that_would_fill_the_disk_is_refused_before_the_service_stops(env, monkeypatch):
    import shutil as _shutil

    from mas import stack_backups

    client, host, db, backups, calls, state, h = env
    name = backups.backup("mc")
    calls.clear()
    size = (backups.dir("mc") / name).stat().st_size
    monkeypatch.setattr(stack_backups.shutil, "disk_usage",
                        lambda p: _shutil._ntuple_diskusage(10 ** 12, 10 ** 12, size + 1024 ** 3 - 1))
    time.sleep(1.1)
    with pytest.raises(BackupError, match="not enough room"):
        backups.backup("mc")
    assert calls == []  # never stopped for nothing
