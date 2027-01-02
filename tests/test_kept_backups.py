"""Backups of the kept folders: nightly, read back, sent offsite, restored without losing the current folder."""

from __future__ import annotations

import io
import os
import tarfile
from datetime import datetime

from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.deploy import Deployer, unit_file
from mas.host import Host
from mas.kept_backups import KeptBackups

PASSWORD = "correct horse battery"
NIGHT = datetime(2026, 12, 20, 3, 30)


def make(tmp_path, app_type="node", database=True):
    host = Host(tmp_path / "root")
    db = Database(tmp_path / "mas.db")
    deployer = Deployer(host, Config(secret_key_path="/etc/mas/secret.key", apps_dir="/srv/mas/apps"), db,
                        lambda: None)
    db.create_app("web", name="web", repo="acme/web", branch="main", type=app_type, port=7100, mode="managed")
    db.update_app("web", current_release=1)
    db.set_setting("persist:web", '["data", "public/uploads"]')
    host.makedirs("/srv/mas/apps/web/shared/data")
    host.makedirs("/srv/mas/apps/web/shared/public/uploads")
    host.write_text("/srv/mas/apps/web/shared/public/uploads/logo.png", "png")
    if database:
        host.real("/srv/mas/apps/web/shared/data/app.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
    host.makedirs("/etc/systemd/system")
    host.write_text(unit_file("mas-app-web.service", host.init_system), "[Service]\n")
    ran: list[list[str]] = []
    real_run = host.run

    def run(argv, timeout=None):
        if argv[0] == "tar":
            return real_run(argv, timeout)
        ran.append(list(argv))
        from mas.host import CommandResult
        return CommandResult(0, "", "")
    host.run = run
    return host, db, KeptBackups(deployer, keep=3), ran


def names(archive):
    with tarfile.open(archive) as tar:
        return sorted(tar.getnames())


def test_a_database_stops_the_app_during_the_copy(tmp_path):
    host, db, backups, ran = make(tmp_path)
    name = backups.backup("web")
    assert ["systemctl", "stop", "mas-app-web.service"] in ran and ["systemctl", "start", "mas-app-web.service"] in ran
    assert ran.index(["systemctl", "stop", "mas-app-web.service"]) < ran.index(["systemctl", "start", "mas-app-web.service"])
    assert "data/public/uploads/logo.png" in names(backups.dir("web") / name)
    assert "data/data/app.db" in names(backups.dir("web") / name)
    assert backups.verify("web", name)["ok"]
    assert not list(backups.dir("web").glob(".*partial"))


def test_uploads_alone_keep_the_app_running(tmp_path):
    _host, _db, backups, ran = make(tmp_path, database=False)
    backups.backup("web")
    assert not any(a[:2] == ["systemctl", "stop"] for a in ran)


def test_nightly_once_read_back_and_sent_offsite(tmp_path):
    host, db, backups, _ran = make(tmp_path)
    sent = []
    backups.offsite = type("Off", (), {"upload": lambda self, p: sent.append(p.name)})()
    db.create_app("bare", name="bare", repo="acme/bare", branch="main", type="node", port=7101, mode="managed")
    db.update_app("bare", current_release=1)  # no kept folder: nothing to back up
    assert backups.auto_backup(datetime(2026, 12, 20, 14, 0)) == []  # in the day: no
    done = backups.auto_backup(NIGHT)
    assert len(done) == 1 and done[0].startswith("web-") and sent == done
    assert backups.checks()["web"][done[0]]["ok"]
    assert backups.auto_backup(NIGHT) == []  # once a night


def test_rotation_keeps_the_newest_ones(tmp_path):
    _host, _db, backups, _ran = make(tmp_path, database=False)
    folder = backups.dir("web")
    folder.mkdir(parents=True)
    for day in range(1, 6):
        (folder / f"web-202612{day:02d}-030000.tar.gz").write_bytes(b"old")
    backups.backup("web")
    assert len(backups.list("web")) == 3


def test_restore_keeps_the_current_folder_aside(tmp_path):
    host, db, backups, ran = make(tmp_path, app_type="php", database=False)
    name = backups.backup("web")
    host.write_text("/srv/mas/apps/web/shared/public/uploads/logo.png", "changed")
    host.write_text("/srv/mas/apps/web/shared/public/uploads/new.png", "new")
    out = backups.restore("web", name)
    assert "shared.before-restore" in out
    assert host.read_text("/srv/mas/apps/web/shared/public/uploads/logo.png") == "png"
    assert not host.exists("/srv/mas/apps/web/shared/public/uploads/new.png")
    assert host.read_text("/srv/mas/apps/web/shared.before-restore/public/uploads/new.png") == "new"
    assert any(a[:3] == ["chown", "-R", "-h"] and a[-1].endswith("shared/public/uploads") for a in ran)
    import stat as _stat
    above = host.real("/srv/mas/apps/web/shared/public").stat()
    assert _stat.S_IMODE(above.st_mode) == 0o755 and above.st_uid == os.geteuid()  # root's folder above
    backups.restore("web", name)  # a second restore never deletes the first copy put aside
    asides = sorted(p.name for p in host.real("/srv/mas/apps/web").iterdir() if p.name.startswith("shared.before"))
    assert len(asides) == 2
    assert not any(p.name.startswith(".restore-") for p in host.real("/srv/mas/apps/web").iterdir())


def test_an_archive_leading_outside_is_never_unpacked(tmp_path):
    host, _db, backups, _ran = make(tmp_path, database=False)
    folder = backups.dir("web")
    folder.mkdir(parents=True)
    bad = folder / "web-20261201-030000.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        info = tarfile.TarInfo("data/../../../../etc/cron.d/x")
        payload = b"* * * * * root id\n"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    try:
        backups.restore("web", bad.name)
    except Exception as exc:  # noqa: BLE001
        assert "cannot be restored" in str(exc)
    else:
        raise AssertionError("restored")
    assert host.read_text("/srv/mas/apps/web/shared/public/uploads/logo.png") == "png"
    assert not host.exists("/etc/cron.d/x")


def test_the_dashboard_lists_backs_up_and_retires(tmp_path):
    host = Host(tmp_path / "root")
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(host, Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key",
                                  apps_dir="/srv/mas/apps"), db, background=False)
    client = TestClient(app)
    h = {"X-CSRF-Token": client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]}
    db.create_app("web", name="web", repo="acme/web", branch="main", type="static", mode="managed")
    db.set_setting("persist:web", '["uploads"]')
    host.makedirs("/srv/mas/apps/web/shared/uploads")
    host.write_text("/srv/mas/apps/web/shared/uploads/a.txt", "a")
    r = client.get("/api/apps/web/persistent/backups")
    assert r.status_code == 200 and r.json()["backups"] == [] and r.json()["nightly"] is False  # not deployed
    name = app.state.kept_backups.backup("web")
    assert [b["name"] for b in client.get("/api/apps/web/persistent/backups").json()["backups"]] == [name]
    assert client.post("/api/apps/web/persistent/backups/../x/restore", headers=h).status_code in (400, 404)
    assert client.post("/api/apps/web/persistent/backups/web-1.tar.gz/verify", headers=h).status_code == 400
    r = client.delete("/api/apps/web", headers=h)
    assert r.status_code == 200 and any("kept folders kept in" in d for d in r.json()["done"])
    assert not app.state.kept_backups.dir("web").exists()
    assert list(app.state.kept_backups.root.glob("web.removed-*/web-*.tar.gz"))
    # the app's files are set aside too: a new app named web starts without the old uploads
    assert any("its files (kept folders included) are kept in /srv/mas/apps/web.removed-" in d for d in r.json()["done"])
    assert not host.exists("/srv/mas/apps/web/shared/uploads/a.txt")
    aside = [n for n in host.listdir("/srv/mas/apps") if n.startswith("web.removed-")]
    assert host.read_text(f"/srv/mas/apps/{aside[0]}/shared/uploads/a.txt") == "a"


def test_the_cli_lists_them(tmp_path):
    from typer.testing import CliRunner
    from mas import cli
    from tests.fixtures import server
    db_path = tmp_path / "mas.db"
    db = Database(db_path)
    db.create_app("web", name="web", repo="acme/web", branch="main", type="node", port=7100, mode="managed")
    folder = tmp_path / "backups" / "apps" / "web"
    folder.mkdir(parents=True)
    (folder / "web-20261201-030000.tar.gz").write_bytes(b"x" * 2048)
    root = server.build(tmp_path / "srv")
    runner = CliRunner()
    out = runner.invoke(cli.app, ["--fixture", str(root), "--db", str(db_path), "backup", "kept", "web"])
    assert out.exit_code == 0 and "web-20261201-030000.tar.gz" in out.output, out.output
    out = runner.invoke(cli.app, ["--fixture", str(root), "--db", str(db_path), "backup", "kept", "nope"])
    assert out.exit_code == 1 and "unknown app" in out.output


def test_an_archive_writing_through_its_own_link_is_refused(tmp_path):
    _host, _db, backups, _ran = make(tmp_path, database=False)
    folder = backups.dir("web")
    folder.mkdir(parents=True)
    bad = folder / "web-20261201-030000.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        link = tarfile.TarInfo("data/etc")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc"
        tar.addfile(link)
        info = tarfile.TarInfo("data/etc/cron.d/x")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    check = backups.verify("web", bad.name)
    assert not check["ok"] and "through a link" in check["error"]


def test_what_the_app_plants_in_its_folder_never_reaches_root(tmp_path):
    """A FIFO does not hang the copy, a link is kept as a link (never read through), only regular files are read."""
    import os
    import threading
    host, _db, backups, _ran = make(tmp_path, database=False)
    shared = host.real("/srv/mas/apps/web/shared")
    secret = tmp_path / "root-secret"
    secret.write_text("root:$6$hash")
    os.mkfifo(shared / "data" / "pipe")
    os.symlink(secret, shared / "data" / "app.db")  # named like a database, leads to a root file
    os.symlink(tmp_path, shared / "data" / "outside")  # a folder outside
    done = []
    worker = threading.Thread(target=lambda: done.append(backups.backup("web")), daemon=True)
    worker.start()
    worker.join(20)
    assert done, "the copy hung"
    assert not backups.has_database("web")
    with tarfile.open(backups.dir("web") / done[0]) as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert "data/data/pipe" not in members
        assert members["data/data/app.db"].issym() and members["data/data/app.db"].linkname == str(secret)
        assert members["data/data/outside"].issym()
        assert not any("root-secret" in n for n in members)
        for m in members.values():
            if m.isfile():
                assert b"root:" not in tar.extractfile(m).read()
    assert backups.verify("web", done[0])["ok"]


def test_a_hard_link_or_a_device_in_an_archive_is_refused(tmp_path):
    _host, _db, backups, _ran = make(tmp_path, database=False)
    folder = backups.dir("web")
    folder.mkdir(parents=True)
    for n, member in ((1, ("data/x", tarfile.LNKTYPE, "/etc/shadow")), (2, ("data/sda", tarfile.BLKTYPE, ""))):
        bad = folder / f"web-2026120{n}-030000.tar.gz"
        with tarfile.open(bad, "w:gz") as tar:
            info = tarfile.TarInfo(member[0])
            info.type, info.linkname = member[1], member[2]
            tar.addfile(info)
        assert not backups.verify("web", bad.name)["ok"]


def test_another_users_file_hard_linked_in_is_left_out(tmp_path):
    import os
    host, _db, backups, _ran = make(tmp_path, database=False)
    secret = host.real("/srv/mas/apps/web/shadow-copy")
    secret.write_text("root:$6$hash")
    os.link(secret, host.real("/srv/mas/apps/web/shared/data/linked"))  # nlink 2, owned by root
    host.user_ids = lambda name: (4242, 4242)  # the app's uid
    name = backups.backup("web")
    with tarfile.open(backups.dir("web") / name) as tar:
        assert "data/data/linked" not in tar.getnames()


def test_a_failed_night_is_on_the_health_page_until_one_succeeds(tmp_path):
    from mas.health import check_backups
    _host, db, backups, _ran = make(tmp_path, database=False)
    real = backups._pack
    backups._pack = lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device"))
    assert backups.auto_backup(NIGHT) == []
    titles = [c.title for c in check_backups(db, directory=str(tmp_path / "none"))]
    assert "The nightly backup of the kept folders of web failed" in titles
    backups._pack = real
    db.set_setting("kept_backup:web", None)
    assert backups.auto_backup(NIGHT)
    assert not any("kept folders of web failed" in c.title for c in check_backups(db, directory=str(tmp_path / "none")))


def test_a_php_sites_sqlite_database_is_copied_whole_while_it_runs(tmp_path):
    """PHP is not stopped: the database comes through SQLite's backup API, its write-ahead log included."""
    import sqlite3

    host, db, backups, ran = make(tmp_path, app_type="php", database=False)
    path = host.real("/srv/mas/apps/web/shared/data/site.db")
    live = sqlite3.connect(path)
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("CREATE TABLE t (v TEXT)")
    live.executemany("INSERT INTO t VALUES (?)", [(str(i),) for i in range(500)])
    live.commit()  # in the -wal file only: a plain copy of site.db would have no table at all
    assert host.real("/srv/mas/apps/web/shared/data/site.db-wal").stat().st_size > 0
    name = backups.backup("web")
    assert not any(a[:2] == ["systemctl", "stop"] for a in ran)
    inside = names(backups.dir("web") / name)
    assert "data/data/site.db" in inside and not [n for n in inside if n.endswith(("-wal", "-shm"))]
    out = tmp_path / "out"
    with tarfile.open(backups.dir("web") / name) as tar:
        tar.extract("data/data/site.db", out, filter="data") if hasattr(tarfile, "data_filter") else \
            tar.extract("data/data/site.db", out)
    copy = sqlite3.connect(out / "data/data/site.db")
    assert copy.execute("SELECT count(*) FROM t").fetchone()[0] == 500
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    live.close()
    assert not list(backups.dir("web").glob(".sqlite-*"))


def test_a_database_swapped_for_a_link_to_another_is_not_read_through_sqlite(tmp_path):
    import os
    import sqlite3

    secret = tmp_path / "secret.db"
    sqlite3.connect(secret).execute("CREATE TABLE secret (v)").connection.commit()
    folder = tmp_path / "kept"
    folder.mkdir()
    sqlite3.connect(folder / "app.db").execute("CREATE TABLE t (v)").connection.commit()
    dir_fd = os.open(folder, os.O_RDONLY)
    try:
        with open(folder / "app.db", "rb") as fh:  # the file checked...
            (folder / "app.db").unlink()
            (folder / "app.db").symlink_to(secret)  # ...then swapped by the app
            assert KeptBackups._sqlite_snapshot(fh, dir_fd, "app.db", tmp_path) is None
        with open(secret, "rb") as fh:
            snap = KeptBackups._sqlite_snapshot(fh, dir_fd, "app.db", tmp_path)  # same file: copied
            assert snap is not None and snap.stat().st_size > 0
    finally:
        os.close(dir_fd)


def test_an_app_that_does_not_stop_is_neither_copied_nor_restored(tmp_path):
    import pytest

    from mas.host import CommandResult
    from mas.stack_backups import BackupError

    host, db, backups, ran = make(tmp_path)
    name = backups.backup("web")
    real_run = host.run

    def run(argv, timeout=None):
        if argv[:2] == ["systemctl", "stop"]:
            ran.append(list(argv))
            return CommandResult(1, "", "stuck")
        return real_run(argv, timeout)
    host.run = run
    with pytest.raises(BackupError, match="could not be stopped"):
        backups.backup("web")
    assert ["systemctl", "start", "mas-app-web.service"] == ran[-1]  # started again all the same
    host.write_text("/srv/mas/apps/web/shared/public/uploads/logo.png", "current")
    with pytest.raises(BackupError, match="nothing was changed"):
        backups.restore("web", name)
    assert host.read_text("/srv/mas/apps/web/shared/public/uploads/logo.png") == "current"
    assert not host.exists("/srv/mas/apps/web/shared.before-restore")
    assert not any(p.name.startswith(".restore-") for p in host.real("/srv/mas/apps/web").iterdir())


def test_a_hard_link_made_through_a_link_of_the_archive_is_refused(tmp_path):
    _host, _db, backups, _ran = make(tmp_path, database=False)
    folder = backups.dir("web")
    folder.mkdir(parents=True)
    bad = folder / "web-20261203-030000.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        for name, kind, target in (("data", tarfile.DIRTYPE, ""), ("data/l", tarfile.SYMTYPE, "/etc"),
                                   ("data/x", tarfile.LNKTYPE, "data/l/shadow")):
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, target
            tar.addfile(info)
    check = backups.verify("web", bad.name)
    assert not check["ok"] and "through a link" in check["error"]
