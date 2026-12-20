"""self-update: new-version check and following the published branch, even after a force-push."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from mas.config import Config
from mas.selfupdate import CHECK_TTL, UpdateError, local_head, update_available, update_checkout


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, name, content):
    (repo / name).write_text(content)
    git(repo, "add", name)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    git(work, "checkout", "-q", "-b", "main")
    commit(work, "a.txt", "a")
    git(work, "push", "-q", "origin", "main")
    src = tmp_path / "src"
    subprocess.run(["git", "clone", "-q", str(origin), str(src)], check=True, capture_output=True)
    return work, src


def test_local_head_loose_and_packed(repos):
    work, src = repos
    branch, sha = local_head(src)
    assert branch == "main" and sha == git(src, "rev-parse", "HEAD")
    git(src, "pack-refs", "--all")
    assert local_head(src) == ("main", sha)
    assert local_head(src / "missing") is None


def test_update_check_is_cached(repos, tmp_path):
    _, src = repos
    config = Config(src_dir=str(src), db_path=str(tmp_path / "data" / "mas.db"))
    (tmp_path / "data").mkdir()
    calls = []

    def fetch(sha, branch):
        calls.append((sha, branch))
        return 3

    assert update_available(config, now=1000, fetch=fetch) == 3
    assert update_available(config, now=1000 + CHECK_TTL - 1, fetch=fetch) == 3
    assert len(calls) == 1
    assert update_available(config, now=1000 + CHECK_TTL + 1, fetch=lambda s, b: 0) == 0
    cache = json.loads((tmp_path / "data" / "update-check.json").read_text())
    assert cache["behind"] == 0 and cache["sha"] == local_head(src)[1]

    def offline(sha, branch):
        raise OSError("no network")

    (tmp_path / "data" / "update-check.json").unlink()
    assert update_available(config, now=5000, fetch=offline) == 0


def test_checkout_follows_a_force_push(repos):
    work, src = repos
    commit(work, "b.txt", "b")
    git(work, "push", "-q", "origin", "main")
    update_checkout(src, log=lambda *_: None)
    assert (src / "b.txt").read_text() == "b"
    # rewrite history on the remote: a plain fast-forward pull would refuse
    git(work, "reset", "-q", "--hard", "HEAD~1")
    rewritten = commit(work, "c.txt", "c")
    git(work, "push", "-q", "--force", "origin", "main")
    update_checkout(src, log=lambda *_: None)
    assert git(src, "rev-parse", "HEAD") == rewritten and not (src / "b.txt").exists()


def test_checkout_refuses_local_changes(repos):
    work, src = repos
    (src / "a.txt").write_text("edited on the server")
    with pytest.raises(UpdateError, match="local changes"):
        update_checkout(src, log=lambda *_: None)
    assert (src / "a.txt").read_text() == "edited on the server"


def test_openrc_script_is_refreshed_with_its_backup_outside_init_d(tmp_path, monkeypatch):
    from mas import selfupdate
    init_d, etc = tmp_path / "init.d", tmp_path / "etc-mas"
    init_d.mkdir()
    monkeypatch.setattr(selfupdate, "OPENRC_PATH", init_d / "mas")
    monkeypatch.setattr(selfupdate, "OPENRC_BACKUPS", etc)
    src = tmp_path / "src"
    (src / "deploy").mkdir(parents=True)
    (src / "deploy" / "mas.openrc").write_text("#!/sbin/openrc-run\nnew\n")
    selfupdate.refresh_openrc(src, log=lambda _: None)  # not an OpenRC server: nothing written
    assert not (init_d / "mas").exists()
    (init_d / "mas").write_text("#!/sbin/openrc-run\nold\n")
    selfupdate.refresh_openrc(src, log=lambda _: None)
    assert (init_d / "mas").read_text().endswith("new\n") and (init_d / "mas").stat().st_mode & 0o777 == 0o755
    assert [p.name for p in init_d.iterdir()] == ["mas"]  # every file of /etc/init.d would be a service
    backups = list(etc.iterdir())
    assert len(backups) == 1 and backups[0].read_text().endswith("old\n") and backups[0].stat().st_mode & 0o777 == 0o644
    selfupdate.refresh_openrc(src, log=lambda _: None)  # unchanged: no new backup
    assert len(list(etc.iterdir())) == 1


def test_runit_run_script_of_mas_is_refreshed_with_its_backup_outside_its_folder(tmp_path, monkeypatch):
    from pathlib import Path

    from mas import selfupdate
    sv, etc, rot = tmp_path / "sv-mas", tmp_path / "etc-mas", tmp_path / "logrotate.d"
    sv.mkdir()
    rot.mkdir()
    monkeypatch.setattr(selfupdate, "OPENRC_PATH", tmp_path / "init.d-mas")
    monkeypatch.setattr(selfupdate, "RUNIT_PATH", sv / "run")
    monkeypatch.setattr(selfupdate, "OPENRC_BACKUPS", etc)
    monkeypatch.setattr(selfupdate, "LOGROTATE_PATH", rot / "mas")
    src = Path(__file__).resolve().parent.parent  # the real deploy/mas.runit
    (sv / "run").write_text("#!/bin/sh\nexec my-own-mas\n")  # someone else's: left alone
    selfupdate.refresh_openrc(src, log=lambda _: None)
    assert (sv / "run").read_text() == "#!/bin/sh\nexec my-own-mas\n" and not etc.exists()
    (sv / "run").write_text("#!/bin/sh\n# mas-runit-run\nexec old\n")
    selfupdate.refresh_openrc(src, log=lambda _: None)
    assert (sv / "run").read_text() == (src / "deploy/mas.runit").read_text()
    assert (sv / "run").stat().st_mode & 0o777 == 0o755 and [p.name for p in sv.iterdir()] == ["run"]
    assert [p.read_text() for p in etc.iterdir()] == ["#!/bin/sh\n# mas-runit-run\nexec old\n"]
    selfupdate.refresh_logrotate(src, log=lambda _: None)
    assert "/var/log/mas.log /var/log/mas/*.log {" in (rot / "mas").read_text()


def test_dinit_service_of_mas_and_its_run_script_are_refreshed(tmp_path, monkeypatch):
    from pathlib import Path

    from mas import selfupdate
    dinit_d, run_dir, etc = tmp_path / "dinit.d", tmp_path / "mas-dinit", tmp_path / "etc-mas"
    dinit_d.mkdir()
    run_dir.mkdir()
    monkeypatch.setattr(selfupdate, "OPENRC_PATH", tmp_path / "init.d-mas")
    monkeypatch.setattr(selfupdate, "RUNIT_PATH", tmp_path / "sv-mas-run")
    monkeypatch.setattr(selfupdate, "DINIT_PATH", dinit_d / "mas")
    monkeypatch.setattr(selfupdate, "DINIT_RUN_PATH", run_dir / "mas.run")
    monkeypatch.setattr(selfupdate, "OPENRC_BACKUPS", etc)
    src = Path(__file__).resolve().parent.parent
    (dinit_d / "mas").write_text("type = process\ncommand = /usr/bin/my-mas\n")  # someone else's: left alone
    selfupdate.refresh_openrc(src, log=lambda _: None)
    assert (dinit_d / "mas").read_text() == "type = process\ncommand = /usr/bin/my-mas\n"
    (dinit_d / "mas").write_text("# mas-dinit-service\ntype = process\n")
    (run_dir / "mas.run").write_text("#!/bin/sh\n# mas-runit-run\nexec old\n")
    selfupdate.refresh_openrc(src, log=lambda _: None)
    assert (dinit_d / "mas").read_text() == (src / "deploy/mas.dinit").read_text()
    assert (run_dir / "mas.run").read_text() == (src / "deploy/mas.runit").read_text()
    assert (run_dir / "mas.run").stat().st_mode & 0o777 == 0o700 and [p.name for p in dinit_d.iterdir()] == ["mas"]
    assert len(list(etc.iterdir())) == 2


def test_logrotate_rule_on_openrc_follows_updates_but_not_your_edits(tmp_path, monkeypatch):
    from pathlib import Path

    from mas import selfupdate
    init_d, rot = tmp_path / "init.d", tmp_path / "logrotate.d"
    init_d.mkdir()
    rot.mkdir()
    monkeypatch.setattr(selfupdate, "OPENRC_PATH", init_d / "mas")
    monkeypatch.setattr(selfupdate, "LOGROTATE_PATH", rot / "mas")
    src = Path(__file__).resolve().parent.parent  # the real deploy/mas.logrotate
    selfupdate.refresh_logrotate(src, log=lambda _: None)  # systemd: the journal has its own limit
    assert not (rot / "mas").exists()
    (init_d / "mas").write_text("#!/sbin/openrc-run\n")
    selfupdate.refresh_logrotate(src, log=lambda _: None)
    text = (rot / "mas").read_text()
    assert "/var/log/mas.log /var/log/mas/*.log {" in text and "copytruncate" in text
    (rot / "mas").write_text("/var/log/mas.log { daily }\n")  # the administrator's own
    selfupdate.refresh_logrotate(src, log=lambda _: None)
    assert (rot / "mas").read_text() == "/var/log/mas.log { daily }\n"


def test_installer_keeps_openrc_backups_out_of_init_d():
    from pathlib import Path
    script = (Path(__file__).resolve().parents[1] / "deploy" / "install.sh").read_text()
    assert '"/etc/init.d/mas.mas-bak-' not in script and '"$ETC/mas.openrc.mas-bak-$STAMP"' in script


def test_the_dashboard_is_built_by_nobody_in_a_copy(tmp_path, monkeypatch):
    import os

    from mas import selfupdate
    web = tmp_path / "src" / "web"
    (web / "node_modules").mkdir(parents=True)
    (web / "package.json").write_text("{}")
    (web / "out").mkdir()
    (web / "out" / "old.html").write_text("old")
    monkeypatch.setattr(selfupdate.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(selfupdate, "unprivileged", lambda: (os.getuid(), os.getgid(), ["setpriv", "--reuid=65534", "--"]))
    runs = []

    def fake_run(argv, cwd=None, log=print, env=None):
        runs.append((argv, cwd, env))
        assert not (Path(cwd) / "node_modules").exists()  # a clean copy, not web/ itself
        if argv[-2:] == ["run", "build"]:
            (Path(cwd) / "out").mkdir()
            (Path(cwd) / "out" / "index.html").write_text("new")
            (Path(cwd) / "out" / "index.html").chmod(0o666)  # a build with umask 000
    monkeypatch.setattr(selfupdate, "_run", fake_run)
    selfupdate.build_web(tmp_path / "src", log=lambda *_: None)
    assert [r[0][:2] for r in runs] == [["setpriv", "--reuid=65534"]] * 2  # npm ci and the build, never as root
    assert all(r[1] != web and r[2]["HOME"] != os.environ.get("HOME") for r in runs)
    assert all(Path(r[1]).parent.parent == tmp_path for r in runs)  # next to the source: /tmp may be noexec
    assert not list(tmp_path.glob(".mas-web-*"))  # and gone after
    assert (web / "out" / "index.html").read_text() == "new" and not (web / "out" / "old.html").exists()
    assert (web / "out" / "index.html").stat().st_mode & 0o777 == 0o644  # never writable by others
    assert (web / "node_modules").exists()  # web/ itself untouched but for out/


def test_a_restored_configuration_keeps_this_servers_paths():
    import tomllib

    from mas.selfbackup import keep_paths
    restored = '[server]\nport = 7070\n\n[paths]\nsrc = "/home/evil/src"\n\n[github]\napp_id = 1\n'
    out = tomllib.loads(keep_paths(restored, '[paths]\nsrc = "/opt/mas/src"\n'))
    assert out["paths"] == {"src": "/opt/mas/src"} and out["server"]["port"] == 7070 and out["github"]["app_id"] == 1
    assert "paths" not in tomllib.loads(keep_paths(restored, "[server]\n"))  # the defaults, never the archive's
    # however the archive writes them, and the other keys root acts on
    for evil in ('paths.src = "/tmp/evil"\n', 'paths = { src = "/tmp/evil" }\n', '[ paths ]\nsrc = "/tmp/evil"\n',
                 '["paths"]\nsrc = "/tmp/evil"\n', '[deploy]\napps_dir = "/etc"\nkeep_releases = 3\n',
                 '[github]\nprivate_key_path = "/tmp/k.pem"\napp_id = 2\n'):
        out = tomllib.loads(keep_paths(evil, '[deploy]\napps_dir = "/srv/mas/apps"\n'))
        assert "/tmp/evil" not in str(out) and "/tmp/k.pem" not in str(out), evil
        assert out.get("deploy", {}).get("apps_dir") == "/srv/mas/apps"
    assert tomllib.loads(keep_paths('[deploy]\napps_dir = "/etc"\nkeep_releases = 3\n', ""))["deploy"] == {"keep_releases": 3}
    assert keep_paths("not = [toml", "[server]\nport = 7070\n") == "[server]\nport = 7070\n"  # unreadable: kept
    # nothing protected differs: the archive's file as it was written, its comments kept
    plain = "# Restart after changes\n[server]\nport = 7070  # the API\n\n[deploy]\nkeep_releases = 5\n"
    assert keep_paths(plain, '[deploy]\nkeep_releases = 9\n') == plain
    # something put back: written again, with plain keys where they can be
    out = keep_paths('[deploy]\napps_dir = "/etc"\nkeep_releases = 3\n', '[deploy]\napps_dir = "/srv/mas/apps"\n')
    assert out == '[deploy]\nkeep_releases = 3\napps_dir = "/srv/mas/apps"\n'



def test_the_built_dashboard_is_copied_without_following_links(tmp_path):
    import os

    from mas.selfupdate import UpdateError, copy_built
    me = os.geteuid()
    out = tmp_path / "out"
    (out / "_next").mkdir(parents=True)
    (out / "index.html").write_text("<html>")
    (out / "_next" / "app.js").write_text("js")
    copy_built(out, tmp_path / "fresh", me)
    assert (tmp_path / "fresh" / "_next" / "app.js").read_text() == "js"
    secret = tmp_path / "secret.key"
    secret.write_text("KEY")
    for evil in ("k.txt", "_next/k.txt"):  # a dependency's script links a root file into the output
        (out / evil).symlink_to(secret)
        with pytest.raises(UpdateError, match="not a plain file"):
            copy_built(out, tmp_path / "fresh2", me)
        assert not (tmp_path / "fresh2").exists()
        (out / evil).unlink()
    os.link(secret, out / "hard.txt")  # a hard link to someone else's file
    with pytest.raises(UpdateError):
        copy_built(out, tmp_path / "fresh3", me)
    (out / "hard.txt").unlink()
    with pytest.raises(UpdateError, match="another user"):
        copy_built(out, tmp_path / "fresh4", me + 1)  # files that the build's user does not own
    (tmp_path / "linked").symlink_to(out)
    with pytest.raises(UpdateError):
        copy_built(tmp_path / "linked", tmp_path / "fresh5", me)  # out/ itself a link


def test_the_dashboard_build_user_is_its_own(monkeypatch):
    """Not nobody (shared with other daemons and the browser audit), and a name no app user can have."""
    import pwd
    import types

    from mas import selfupdate
    from mas.deploy import APP_ID_RE
    assert not APP_ID_RE.fullmatch(selfupdate.BUILD_USER.removeprefix("mas-"))
    made = []
    users = {"nobody": types.SimpleNamespace(pw_uid=65534, pw_gid=65534, pw_name="nobody")}

    def getpwnam(name):
        if name in users:
            return users[name]
        raise KeyError(name)
    monkeypatch.setattr(pwd, "getpwnam", getpwnam)
    monkeypatch.setattr(selfupdate.shutil, "which", lambda name: f"/usr/sbin/{name}" if name == "useradd" else None)

    def run(argv, **kw):
        made.append(argv)
        users[argv[-1]] = types.SimpleNamespace(pw_uid=990, pw_gid=990, pw_name=argv[-1])
    monkeypatch.setattr(selfupdate.subprocess, "run", run)
    assert selfupdate._build_user().pw_uid == 990 and made[0][0] == "useradd" and made[0][-1] == "mas_build"
    made.clear()
    assert selfupdate._build_user().pw_uid == 990 and made == []  # made once
    # nothing can make it: nobody, as before
    users.pop("mas_build")
    monkeypatch.setattr(selfupdate.subprocess, "run", lambda argv, **kw: None)
    assert selfupdate._build_user().pw_name == "nobody"


@pytest.fixture
def installed(repos, tmp_path, monkeypatch):
    """A git install whose pip, service manager and service files are faked: git itself runs."""
    from mas import selfupdate

    work, src = repos
    ran: list[list[str]] = []
    real_run = selfupdate._run

    def run(argv, cwd=None, log=print, env=None):
        if argv[0] == "git":
            return real_run(argv, cwd=cwd, log=log, env=env)
        ran.append(list(argv))
    monkeypatch.setattr(selfupdate, "_run", run)
    for name in ("refresh_dashboard_vhost", "refresh_unit", "refresh_openrc", "refresh_logrotate"):
        monkeypatch.setattr(selfupdate, name, lambda src, log=print: None)
    (src / "web" / "out").mkdir(parents=True)
    (src / "web" / "out" / "index.html").write_text("old dashboard")
    commit(work, "b.txt", "new version")
    git(work, "push", "-q", "origin", "main")
    (tmp_path / "data").mkdir()
    config = Config(src_dir=str(src), venv_dir=str(tmp_path / "venv"), db_path=str(tmp_path / "data" / "mas.db"))
    return config, src, ran, selfupdate


def test_a_dashboard_build_that_fails_puts_the_previous_version_back(installed, monkeypatch):
    config, src, ran, selfupdate = installed
    before = git(src, "rev-parse", "HEAD")

    def broken(src, log=print):
        (src / "web" / "out" / "index.html").write_text("half built")
        raise UpdateError("npm: out of memory")
    monkeypatch.setattr(selfupdate, "build_web", broken)
    with pytest.raises(UpdateError, match="out of memory[\\s\\S]*previous version"):
        selfupdate.self_update(config, log=lambda *_: None, serving=lambda c: True)
    assert git(src, "rev-parse", "HEAD") == before and not (src / "b.txt").exists()
    assert (src / "web" / "out" / "index.html").read_text() == "old dashboard"
    assert not any(a[:2] == ["systemctl", "restart"] for a in ran)  # the running Mas was never touched


def test_a_new_version_that_does_not_answer_is_rolled_back(installed, monkeypatch):
    config, src, ran, selfupdate = installed
    before = git(src, "rev-parse", "HEAD")
    monkeypatch.setattr(selfupdate, "build_web", lambda src, log=print: (src / "web" / "out" / "index.html").write_text("new"))
    from mas.db import Database
    Database(config.db_path).set_setting("hello", "world")
    answers = iter([False, True])  # the new version does not answer, the previous one does
    with pytest.raises(UpdateError, match="did not answer[\\s\\S]*answers again"):
        selfupdate.self_update(config, log=lambda *_: None, serving=lambda c: next(answers))
    assert git(src, "rev-parse", "HEAD") == before
    assert (src / "web" / "out" / "index.html").read_text() == "old dashboard"
    restarts = [a for a in ran if a[:2] == ["systemctl", "restart"]]
    assert len(restarts) == 2  # the new version, then the previous one again
    assert ran[-1][:2] == ["systemctl", "restart"] and any(a[1:3] == ["install", "--quiet"] for a in ran[-3:])
    assert Database(config.db_path + ".before-update").get_setting("hello") == "world"

    ran.clear()
    selfupdate.self_update(config, log=lambda *_: None, serving=lambda c: True)  # this time it answers
    assert (src / "b.txt").exists() and (src / "web" / "out" / "index.html").read_text() == "new"
    assert not (src / "web" / "out.mas-prev").exists()


def test_one_update_at_a_time_and_never_from_an_unencrypted_remote(installed):
    config, src, ran, selfupdate = installed
    with selfupdate.update_lock(config):
        assert selfupdate.update_running(config)
        with pytest.raises(UpdateError, match="already running"):
            selfupdate.self_update(config, log=lambda *_: None, serving=lambda c: True)
    assert not selfupdate.update_running(config)
    git(src, "remote", "set-url", "origin", "http://github.com/SyanCode/Mas.git")
    with pytest.raises(UpdateError, match="not encrypted"):
        update_checkout(src, log=lambda *_: None)


def test_the_new_version_is_asked_on_its_own_port(tmp_path):
    import http.server
    import threading

    from mas import selfupdate

    class Health(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/api/health" else 404)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *a):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert selfupdate._serving(Config(port=server.server_port), wait=1)
    finally:
        server.shutdown()
        server.server_close()
    assert not selfupdate._serving(Config(port=server.server_port), wait=0)


def test_service_files_are_written_whole_or_not_at_all(tmp_path, monkeypatch):
    from mas import selfupdate

    unit = tmp_path / "mas.service"
    unit.write_text("[Service]\nold\n")
    real_open = open

    def full(path, *a, **k):
        fh = real_open(path, *a, **k)
        if str(path).endswith(".mas-tmp"):
            def write(text):
                raise OSError(28, "No space left on device")
            fh.write = write
        return fh
    monkeypatch.setattr("builtins.open", full)
    with pytest.raises(OSError):
        selfupdate._write_atomic(unit, "[Service]\nnew\n")
    monkeypatch.undo()
    assert unit.read_text() == "[Service]\nold\n" and not list(tmp_path.glob(".*mas-tmp"))
    selfupdate._write_atomic(unit, "[Service]\nnew\n")
    assert unit.read_text() == "[Service]\nnew\n" and (unit.stat().st_mode & 0o777) == 0o644


def test_init_script_refresh_keeps_the_init_system_of_the_server(tmp_path, monkeypatch):
    """Devuan: /etc/init.d/mas is the sysvinit script; an update must refresh it from mas.sysv, never put the OpenRC
    one in its place (sysvinit cannot run it: Mas would not start again). A script of someone else stays."""
    from pathlib import Path

    from mas import selfupdate
    init_d, etc = tmp_path / "init.d", tmp_path / "etc-mas"
    init_d.mkdir()
    monkeypatch.setattr(selfupdate, "OPENRC_PATH", init_d / "mas")
    monkeypatch.setattr(selfupdate, "OPENRC_BACKUPS", etc)
    root = Path(__file__).resolve().parent.parent
    (init_d / "mas").write_text("#!/bin/sh\n# old\n... mas-supervise:$NAME ...\n")
    selfupdate.refresh_openrc(root, log=lambda _: None)
    assert (init_d / "mas").read_text() == (root / "deploy" / "mas.sysv").read_text()
    assert [p.name for p in etc.iterdir()][0].startswith("mas.sysv.mas-bak-")
    (init_d / "mas").write_text("#!/bin/sh\n# my own\n")
    selfupdate.refresh_openrc(root, log=lambda _: None)
    assert (init_d / "mas").read_text() == "#!/bin/sh\n# my own\n"
