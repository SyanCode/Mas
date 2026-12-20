"""Backup and restore of Mas itself."""

from __future__ import annotations

import io
from pathlib import Path
import tarfile

import pytest

from mas import selfbackup
from mas.config import Config
from mas.db import Database


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(selfbackup, "CONFIG_PATH", str(tmp_path / "config.toml"))
    (tmp_path / "config.toml").write_text("[server]\nport = 7070\n")
    (tmp_path / "secret.key").write_text("key-1")
    config = Config(db_path=str(tmp_path / "mas.db"), secret_key_path=str(tmp_path / "secret.key"),
                    github_private_key_path=str(tmp_path / "missing.pem"))
    db = Database(config.db_path)
    db.set_setting("hello", "world")
    return config, db, tmp_path


def test_backup_then_restore(cfg):
    config, db, tmp = cfg
    archive = selfbackup.create(config, tmp / "out")
    assert (archive.stat().st_mode & 0o777) == 0o600
    info = selfbackup.inspect(archive)
    assert info["files"] == ["config.toml", "secret.key"]  # the absent GitHub key is skipped
    db.set_setting("hello", "changed")
    (tmp / "secret.key").write_text("key-2")
    done = selfbackup.restore(config, archive)
    assert config.db_path in done
    assert Database(config.db_path).get_setting("hello") == "world"
    assert (tmp / "secret.key").read_text() == "key-1"
    assert (tmp / "secret.key.before-restore").read_text() == "key-2"
    # a second restore keeps the first copy under its date instead of writing over it
    (tmp / "secret.key").write_text("key-3")
    selfbackup.restore(config, archive)
    assert (tmp / "secret.key.before-restore").read_text() == "key-3"
    assert [p.read_text() for p in tmp.glob("secret.key.before-restore-*")] == ["key-2"]


def test_keeps_only_the_latest(cfg):
    config, _, tmp = cfg
    for i in range(4):
        selfbackup.create(config, tmp / "out", keep=2, now=1_700_000_000 + i)
    assert len(selfbackup.list_backups(tmp / "out")) == 2


def test_refuses_foreign_or_unsafe_archives(cfg, tmp_path):
    config, *_ = cfg
    evil = tmp_path / "evil.tar.gz"
    with tarfile.open(evil, "w:gz") as tar:
        data = b"x"
        info = tarfile.TarInfo("../../etc/passwd")
        info.size = 1
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(selfbackup.SelfBackupError):
        selfbackup.restore(config, evil)
    junk = tmp_path / "junk.tar.gz"
    junk.write_bytes(b"not an archive")
    with pytest.raises(selfbackup.SelfBackupError):
        selfbackup.inspect(junk)


def test_nightly_runs_once_in_the_window_and_can_be_turned_off(cfg):
    from datetime import datetime
    config, db, tmp = cfg
    night = datetime(2026, 11, 14, 3, 30).timestamp()
    day = datetime(2026, 11, 14, 15, 0).timestamp()
    assert selfbackup.nightly(db, config, day, tmp / "n") is None  # not at 3 p.m.
    first = selfbackup.nightly(db, config, night, tmp / "n")
    assert first and first.exists()
    assert selfbackup.nightly(db, config, night + 600, tmp / "n") is None  # once per night
    db.set_setting("selfbackup:last", "0")
    db.set_setting(selfbackup.AUTO, "0")
    assert selfbackup.nightly(db, config, night, tmp / "n") is None


def test_api_lists_and_runs_but_never_downloads(tmp_path, monkeypatch):
    from tests.test_notify import make
    monkeypatch.setattr(selfbackup, "BACKUP_DIR", str(tmp_path / "bk"))
    client, db, n, hooks, h = make(tmp_path)
    got = client.get("/api/self-backup").json()
    assert got["auto"] is True and got["backups"] == []
    assert client.put("/api/self-backup", headers=h, json={"auto": False}).json()["auto"] is False
    from mas import auth
    assert not auth.api_token_allowed("/api/self-backup")


def test_cli_backup_create_list_restore(tmp_path, monkeypatch):
    import server
    from typer.testing import CliRunner

    from mas import selfbackup
    from mas.cli import app

    monkeypatch.setattr(selfbackup, "CONFIG_PATH", str(tmp_path / "no-config.toml"))
    fixture = server.build(tmp_path / "srv")
    db_path = tmp_path / "mas.db"
    Database(db_path).set_setting("hello", "world")
    base = ["--fixture", str(fixture), "--db", str(db_path)]
    run = CliRunner()
    made = run.invoke(app, [*base, "backup", "create", "-o", str(tmp_path / "out")])
    assert made.exit_code == 0, made.output
    (archive,) = (tmp_path / "out").glob("mas-*.tar.gz")
    assert archive.name in run.invoke(app, ["backup", "list", str(tmp_path / "out")]).output
    Database(db_path).set_setting("hello", "changed")
    refused = run.invoke(app, [*base, "backup", "restore", str(archive)], input="n\n")
    assert refused.exit_code != 0 and Database(db_path).get_setting("hello") == "changed"  # asks first
    done = run.invoke(app, [*base, "backup", "restore", str(archive), "--yes"])
    assert done.exit_code == 0, done.output
    assert Database(db_path).get_setting("hello") == "world" and (tmp_path / "mas.db.before-restore").exists()
    bad = tmp_path / "bad.tar.gz"
    bad.write_bytes(b"nope")
    assert run.invoke(app, [*base, "backup", "restore", str(bad), "--yes"]).exit_code != 0


def test_cli_restores_an_encrypted_remote_copy(tmp_path, monkeypatch):
    import server
    from typer.testing import CliRunner

    from mas import sealedfile, selfbackup
    from mas.cli import app

    monkeypatch.setattr(selfbackup, "CONFIG_PATH", str(tmp_path / "no-config.toml"))
    fixture = server.build(tmp_path / "srv")
    db_path = tmp_path / "mas.db"
    Database(db_path).set_setting("hello", "world")
    base = ["--fixture", str(fixture), "--db", str(db_path)]
    run = CliRunner()
    assert run.invoke(app, [*base, "backup", "create", "-o", str(tmp_path / "out")]).exit_code == 0
    (archive,) = (tmp_path / "out").glob("mas-*.tar.gz")
    shown = run.invoke(app, [*base, "backup", "key"])
    assert shown.exit_code == 0, shown.output
    key = next(w for w in shown.output.split() if w.startswith("masbk1-"))
    copy = tmp_path / (archive.name + ".enc")
    sealedfile.encrypt_file(archive, copy, key)
    Database(db_path).set_setting("hello", "changed")
    wrong = run.invoke(app, [*base, "backup", "restore", str(copy), "--yes", "--key", sealedfile.new_key()])
    assert wrong.exit_code != 0 and "wrong recovery key" in wrong.output
    assert Database(db_path).get_setting("hello") == "changed"
    done = run.invoke(app, [*base, "backup", "restore", str(copy), "--yes"], input=key + "\n")  # asked for it
    assert done.exit_code == 0, done.output
    assert Database(db_path).get_setting("hello") == "world"
    out = tmp_path / "plain.tar.gz"
    assert run.invoke(app, ["backup", "decrypt", str(copy), "-o", str(out), "--key", key]).exit_code == 0
    assert out.read_bytes() == archive.read_bytes()
    # an older genuine copy put under a newer name in the bucket: flagged, nothing changed without --force
    renamed = tmp_path / "mas-29991231-235959.tar.gz.enc"
    renamed.write_bytes(copy.read_bytes())
    Database(db_path).set_setting("hello", "changed")
    swapped = run.invoke(app, [*base, "backup", "restore", str(renamed), "--yes", "--key", key])
    assert swapped.exit_code != 0 and "older copy put in its place" in swapped.output.replace("\n", " ")
    assert Database(db_path).get_setting("hello") == "changed"


def test_a_backup_that_does_not_read_back_never_replaces_the_good_ones(cfg, monkeypatch):
    config, _, tmp_path = cfg
    out = tmp_path / "keep"
    good = selfbackup.create(config, out, keep=1, now=1_700_000_000)

    def damaged(src, target):
        Path(target).write_bytes(b"not a database")
    monkeypatch.setattr(selfbackup, "_snapshot", damaged)
    with pytest.raises(selfbackup.SelfBackupError, match="does not read back"):
        selfbackup.create(config, out, keep=1, now=1_700_090_000)
    assert [b["name"] for b in selfbackup.list_backups(out)] == [good.name]  # the good one is still there
    assert not list(out.glob("*.tmp"))


def test_restore_refuses_a_backup_that_would_break_mas(tmp_path, monkeypatch):
    import json

    import server
    from cryptography.fernet import Fernet
    from typer.testing import CliRunner

    from mas import envcrypt
    from mas.cli import app

    monkeypatch.setattr(selfbackup, "CONFIG_PATH", str(tmp_path / "no-config.toml"))
    fixture = server.build(tmp_path / "srv")
    key_path = tmp_path / "secret.key"
    good = Fernet.generate_key().decode()
    key_path.write_text(good)
    db_path = tmp_path / "mas.db"
    db = Database(db_path)
    db.create_app("shop", name="shop", repo="acme/shop", branch="main", type="node",
                  env=envcrypt.encrypt_env(Fernet(good.encode()), {"API": "1"}))
    config = Config(db_path=str(db_path), secret_key_path=str(key_path), github_private_key_path=str(tmp_path / "x.pem"))
    # a backup made without its key file (older Mas, or the key was not readable)
    monkeypatch.setattr(selfbackup, "_files", lambda c: {"config.toml": str(tmp_path / "no-config.toml")})
    archive = selfbackup.create(config, tmp_path / "out")
    assert selfbackup.inspect(archive, config)["problems"] == []  # the current key reads it
    key_path.write_text(Fernet.generate_key().decode())  # the key was replaced since
    problems = selfbackup.inspect(archive, config)["problems"]
    assert len(problems) == 1 and "cannot be decrypted" in problems[0]

    # the CLI refuses, changes nothing; --force restores
    (fixture / "commands.json").write_text(json.dumps({"systemctl is-active mas": {"returncode": 0},
                                                       "systemctl stop mas": {"returncode": 0},
                                                       "systemctl start mas": {"returncode": 0}}))
    db.set_setting("hello", "changed")
    base = ["--fixture", str(fixture), "--db", str(db_path)]
    monkeypatch.setattr("mas.cli.load_config", lambda host: Config(secret_key_path=str(key_path),
                                                                   github_private_key_path=str(tmp_path / "x.pem")))
    run = CliRunner()
    refused = run.invoke(app, [*base, "backup", "restore", str(archive), "--yes"])
    assert refused.exit_code != 0 and "cannot be decrypted" in refused.output
    assert Database(db_path).get_setting("hello") == "changed"
    done = run.invoke(app, [*base, "backup", "restore", str(archive), "--yes", "--force"])
    assert done.exit_code == 0, done.output
    assert "started again" in done.output and Database(db_path).get_setting("hello") is None


def test_restore_stops_a_running_mas_and_starts_it_again(tmp_path, monkeypatch):
    import json

    import server
    from typer.testing import CliRunner

    from mas.cli import app

    monkeypatch.setattr(selfbackup, "CONFIG_PATH", str(tmp_path / "no-config.toml"))
    fixture = server.build(tmp_path / "srv")
    db_path = tmp_path / "mas.db"
    Database(db_path).set_setting("hello", "world")
    base = ["--fixture", str(fixture), "--db", str(db_path)]
    run = CliRunner()
    assert run.invoke(app, [*base, "backup", "create", "-o", str(tmp_path / "out")]).exit_code == 0
    (archive,) = (tmp_path / "out").glob("mas-*.tar.gz")
    Database(db_path).set_setting("hello", "changed")

    (fixture / "commands.json").write_text(json.dumps({"systemctl is-active mas": {"returncode": 0},
                                                       "systemctl stop mas": {"returncode": 1}}))
    stuck = run.invoke(app, [*base, "backup", "restore", str(archive), "--yes"])
    assert stuck.exit_code != 0 and "could not be stopped" in stuck.output
    assert Database(db_path).get_setting("hello") == "changed"

    (fixture / "commands.json").write_text(json.dumps({"systemctl is-active mas": {"returncode": 0},
                                                       "systemctl *": {"returncode": 0}}))
    done = run.invoke(app, [*base, "backup", "restore", str(archive), "--yes"])
    assert done.exit_code == 0, done.output
    assert "started again" in done.output and Database(db_path).get_setting("hello") == "world"


def test_a_backup_from_a_newer_mas_is_flagged(cfg, monkeypatch):
    config, db, tmp = cfg
    monkeypatch.setattr(selfbackup, "__version__", "99.0.0")
    archive = selfbackup.create(config, tmp / "out")
    monkeypatch.setattr(selfbackup, "__version__", "1.0.0")
    problems = selfbackup.inspect(archive, config)["problems"]
    assert len(problems) == 1 and "newer Mas" in problems[0]


def test_create_never_writes_through_a_link_left_in_the_output_folder(cfg):
    import time as timemod
    from datetime import datetime, timezone
    config, db, tmp = cfg
    out = tmp / "shared"
    out.mkdir()
    now = timemod.time()
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%d-%H%M%S")
    victim = tmp / "victim.txt"
    victim.write_text("untouched")
    (out / f"mas-{stamp}.tar.tmp").symlink_to(victim)  # the name the archive used to be written under
    archive = selfbackup.create(config, out, now=now)
    assert victim.read_text() == "untouched" and archive.is_file() and not archive.is_symlink()
    assert (archive.stat().st_mode & 0o777) == 0o600


def test_a_full_disk_leaves_no_half_written_backup(tmp_path, monkeypatch):
    import errno
    import pytest
    from mas import selfbackup
    db_path = tmp_path / "mas.db"
    import sqlite3
    sqlite3.connect(db_path).execute("create table t (x)").connection.commit()
    config = Config(db_path=str(db_path), secret_key_path=str(tmp_path / "secret.key"))
    real_open = selfbackup.tarfile.open

    def full(*a, **k):
        tar = real_open(*a, **k)
        def addfile(*_a, **_k):
            raise OSError(errno.ENOSPC, "No space left on device")
        tar.addfile = addfile
        return tar

    monkeypatch.setattr(selfbackup.tarfile, "open", full)
    out = tmp_path / "backups"
    with pytest.raises(selfbackup.SelfBackupError, match="older ones kept"):
        selfbackup.create(config, out)
    assert list(out.iterdir()) == []


def test_files_planted_in_the_output_folder_never_push_the_backups_out(cfg):
    """--output may be a folder others write to: names stamped in the future, links and others' files are not
    backups, and never make the rotation delete the real ones (nor the one just written)."""
    config, _, tmp = cfg
    out = tmp / "shared"
    real = [selfbackup.create(config, out, keep=3, now=1_700_000_000 + i * 86_400) for i in range(2)]
    for day in range(1, 8):  # stamps in 2099
        (out / f"mas-2099010{day}-000000.tar.gz").write_bytes(b"")
    (out / "mas-20990201-000000.tar.gz").symlink_to(real[0])
    last = selfbackup.create(config, out, keep=3, now=1_700_000_000 + 2 * 86_400)
    assert all(p.exists() for p in [*real, last])
    names = [b["name"] for b in selfbackup.list_backups(out)]
    assert "mas-20990201-000000.tar.gz" not in names  # a link is not listed


def test_a_restore_that_fails_halfway_changes_nothing(cfg, monkeypatch):
    """A full disk while the key is written must not leave the backup's database with the current key."""
    import shutil

    config, db, tmp = cfg
    archive = selfbackup.create(config, tmp / "out")
    db.set_setting("hello", "changed")
    (tmp / "secret.key").write_text("key-2")
    real = shutil.copyfile

    def full(src, dst, *a, **k):
        if str(dst).endswith("secret.key.restoring"):
            raise OSError(28, "No space left on device")
        return real(src, dst, *a, **k)
    monkeypatch.setattr(selfbackup.shutil, "copyfile", full)
    with pytest.raises(selfbackup.SelfBackupError, match="nothing was changed"):
        selfbackup.restore(config, archive)
    assert Database(config.db_path).get_setting("hello") == "changed"
    assert (tmp / "secret.key").read_text() == "key-2"
    assert not list(tmp.glob("*.restoring"))

    monkeypatch.setattr(selfbackup.shutil, "copyfile", real)
    real_replace = selfbackup.os.replace

    def refused(src, dst):
        if str(dst) == config.secret_key_path and str(src).endswith(".restoring") and not refused.undoing:
            refused.undoing = True
            raise OSError(30, "Read-only file system")
        return real_replace(src, dst)
    refused.undoing = False
    monkeypatch.setattr(selfbackup.os, "replace", refused)
    with pytest.raises(selfbackup.SelfBackupError, match="undone"):
        selfbackup.restore(config, archive)
    assert Database(config.db_path).get_setting("hello") == "changed"  # the database swapped in is put back
    assert (tmp / "secret.key").read_text() == "key-2"
    assert not list(tmp.glob("*.restoring"))


def test_the_cli_never_restores_under_a_mas_that_has_the_database_open(tmp_path, monkeypatch):
    import server
    from typer.testing import CliRunner

    from mas.cli import app

    monkeypatch.setattr(selfbackup, "CONFIG_PATH", str(tmp_path / "no-config.toml"))
    fixture = server.build(tmp_path / "srv")
    db_path = tmp_path / "mas.db"
    Database(db_path).set_setting("hello", "world")
    base = ["--fixture", str(fixture), "--db", str(db_path)]
    run = CliRunner()
    assert run.invoke(app, [*base, "backup", "create", "-o", str(tmp_path / "out")]).exit_code == 0
    (archive,) = (tmp_path / "out").glob("mas-*.tar.gz")
    Database(db_path).set_setting("hello", "changed")
    monkeypatch.setattr(selfbackup, "holders", lambda path: [4242])  # Mas started by hand, no service manager
    out = run.invoke(app, [*base, "backup", "restore", str(archive), "--yes"])
    assert out.exit_code != 0 and "4242" in out.output
    assert Database(db_path).get_setting("hello") == "changed"


def test_holders_finds_another_process_with_the_file_open(tmp_path):
    import subprocess
    import sys
    import time

    path = tmp_path / "x.db"
    path.write_text("")
    proc = subprocess.Popen([sys.executable, "-c", f"f = open({str(path)!r}); import time; time.sleep(30)"])
    try:
        for _ in range(50):
            if proc.pid in selfbackup.holders(str(path)):
                break
            time.sleep(0.1)
        assert proc.pid in selfbackup.holders(str(path))
    finally:
        proc.kill()
        proc.wait()
    assert selfbackup.holders(str(tmp_path / "nothing")) == []


def test_an_archive_that_unpacks_too_large_is_refused_before_writing(cfg, tmp_path, monkeypatch):
    config, *_ = cfg
    bomb = tmp_path / "bomb.tar.gz"
    with tarfile.open(bomb, "w:gz") as tar:
        info = tarfile.TarInfo("mas.db")
        info.size = 4 * 1024 * 1024  # zeros: a few KB once compressed
        tar.addfile(info, io.BytesIO(b"\0" * info.size))
    assert bomb.stat().st_size < 64 * 1024
    monkeypatch.setattr(selfbackup, "MAX_UNPACKED", 1024 * 1024)
    with pytest.raises(selfbackup.SelfBackupError, match="unpacks into"):
        selfbackup.inspect(bomb)
    monkeypatch.setattr(selfbackup, "MAX_UNPACKED", 1 << 40)
    monkeypatch.setattr(selfbackup, "UNPACK_ROOM", 1 << 60)  # as if the disk were nearly full
    with pytest.raises(selfbackup.SelfBackupError, match="free disk space"):
        selfbackup.inspect(bomb)
