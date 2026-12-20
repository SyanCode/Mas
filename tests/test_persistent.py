"""Folders kept from one release to the next: uploads and SQLite databases survive a deploy."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.deploy import Deployer, DeployError, ReleaseLog, app_paths, check_persistent
from mas.host import Host
from mas.models import ServiceType

PASSWORD = "correct horse battery"


def test_which_folders_can_be_kept():
    assert check_persistent(["public/uploads/", "data", "", "data"]) == ["public/uploads", "data"]
    assert check_persistent(["/storage"]) == ["storage"]  # always a folder of the release
    for bad in (["../etc"], ["node_modules"], [".git"], ["a/../b"], ["public/build"], ["data", "data/db"],
                [f"d{i}" for i in range(11)], "data"):
        with pytest.raises(DeployError):
            check_persistent(bad)


def make(tmp_path):
    host = Host(tmp_path / "root")
    db = Database(tmp_path / "mas.db")
    config = Config(secret_key_path="/etc/mas/secret.key", apps_dir="/srv/mas/apps")
    deployer = Deployer(host, config, db, lambda: None)
    ran = []
    deployer._system = lambda rlog, argv: ran.append(argv)
    host.user_ids = lambda user: (65534, 65534) if os.geteuid() == 0 else None  # the app's user, here nobody
    db.create_app("web", name="web", repo="acme/web", branch="main", type="php", mode="managed")
    db.set_setting("persist:web", '["public/uploads", "data"]')
    return host, deployer, ran, app_paths(config, "web"), ReleaseLog(tmp_path / "r.log")


def release(host, paths, name, uploads=None):
    rel = f"{paths.releases}/{name}"
    host.makedirs(f"{rel}/public")
    host.write_text(f"{rel}/public/index.php", "<?php echo 1;")
    if uploads is not None:
        host.makedirs(f"{rel}/public/uploads")
        host.write_text(f"{rel}/public/uploads/{uploads}", uploads)
    return rel


def test_uploads_survive_a_new_release(tmp_path):
    host, deployer, ran, paths, rlog = make(tmp_path)
    app = deployer.db.get_app("web")
    first = release(host, paths, "a", uploads="logo.png")
    deployer._link_persistent(app, ServiceType.PHP, paths, first, "mas-web", rlog)
    kept = host.real(f"{paths.base}/shared/public/uploads")
    assert os.path.islink(host.real(f"{first}/public/uploads"))
    assert (kept / "logo.png").read_text() == "logo.png"  # the repository's content is the starting point
    assert host.real(f"{paths.base}/shared/data").is_dir()  # not in the repository: made empty
    (kept / "photo.jpg").write_text("a visitor's upload")

    second = release(host, paths, "b", uploads="logo.png")  # the repository still ships its folder
    deployer._link_persistent(app, ServiceType.PHP, paths, second, "mas-web", rlog)
    assert (kept / "photo.jpg").read_text() == "a visitor's upload" and (kept / "logo.png").exists()
    assert not host.real(f"{second}/public/uploads").is_dir() or os.path.islink(host.real(f"{second}/public/uploads"))
    assert os.readlink(host.real(f"{second}/public/uploads")) == f"{paths.base}/shared/public/uploads"
    # the link belongs to the app's user (nginx's disable_symlinks if_not_owner), so does the folder
    if os.geteuid() == 0:
        assert os.lstat(host.real(f"{second}/public/uploads")).st_uid == 65534
    assert any(a[:2] == ["chown", "-h"] and a[-1] == str(kept) for a in ran)


def test_a_repository_cannot_send_the_kept_folder_elsewhere(tmp_path):
    host, deployer, ran, paths, rlog = make(tmp_path)
    app = deployer.db.get_app("web")
    rel = f"{paths.releases}/evil"
    host.makedirs(rel)
    os.symlink("/", host.real(f"{rel}/public"))  # public -> /: public/uploads would be /uploads
    with pytest.raises(DeployError, match="outside the release"):
        deployer._link_persistent(app, ServiceType.PHP, paths, rel, "mas-web", rlog)


def test_the_dashboard_chooses_them(tmp_path):
    host = Host(tmp_path / "root")
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(host, Config(cookie_secure=False, secret_key_path="/etc/mas/secret.key",
                                  apps_dir="/srv/mas/apps"), db, background=False)
    client = TestClient(app)
    h = {"X-CSRF-Token": client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]}
    db.create_app("web", name="web", repo="acme/web", branch="main", type="node", port=7100, mode="managed")
    r = client.put("/api/apps/web/persistent", json={"dirs": ["data"]}, headers=h)
    assert r.status_code == 200 and r.json()["dirs"] == [{"path": "data", "bytes": None}]
    host.makedirs("/srv/mas/apps/web/shared/data")
    host.write_text("/srv/mas/apps/web/shared/data/app.db", "x" * 10)
    assert client.get("/api/apps/web/persistent").json()["dirs"][0]["bytes"] == 10
    assert client.put("/api/apps/web/persistent", json={"dirs": ["../x"]}, headers=h).status_code == 400
    r = client.put("/api/apps/web/persistent", json={"dirs": []}, headers=h)
    assert r.json()["dropped"] == ["data"] and host.exists("/srv/mas/apps/web/shared/data/app.db")  # never deleted
    token = auth.new_api_token()
    db.create_api_token("ci", auth.hash_token(token), db.get_user("admin")["id"], "write", None)
    client.cookies.clear()
    assert client.put("/api/apps/web/persistent", json={"dirs": ["data"]},
                      headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_a_link_planted_above_a_kept_folder_is_refused(tmp_path):
    """An earlier kept folder (data) belongs to the app: if data/x/uploads is kept later, the app may have made
    data/x a link to another app's folder. Root never follows it, and data goes back to root."""
    host, deployer, ran, paths, rlog = make(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "uploads").mkdir()
    os.chmod(victim, 0o700)
    host.makedirs(f"{paths.base}/shared/data")
    os.chmod(host.real(f"{paths.base}/shared/data"), 0o777)  # as the app could leave it
    os.symlink(victim, host.real(f"{paths.base}/shared/data/x"))
    with pytest.raises(DeployError, match="link"):
        deployer.root_folders(f"{paths.base}/shared", ("data", "x"))
    assert oct(victim.stat().st_mode & 0o777) == "0o700"  # untouched
    assert oct(host.real(f"{paths.base}/shared/data").stat().st_mode & 0o777) == "0o755"


def test_app_variables_never_steer_a_root_process():
    """PATH=bin:… with a bin/runuser in the repository, or LD_PRELOAD, would run the repository's code as root."""
    from mas.deploy import as_user
    env = {"PATH": "bin:/usr/bin", "LD_PRELOAD": "./x.so", "NODE_OPTIONS": "--require ./x.js", "API_KEY": "k"}
    argv, root_env = as_user(["sh", "-c", "npm run build"], "mas-web", env, "/usr/local/bin:/usr/bin:/bin")
    assert root_env["PATH"] == "/usr/local/bin:/usr/bin:/bin" and "LD_PRELOAD" not in root_env
    assert "NODE_OPTIONS" not in root_env and root_env["API_KEY"] == "k"
    assert argv[:4] == ["runuser", "-u", "mas-web", "--"]
    assert argv[4:8] == ["env", "PATH=bin:/usr/bin", "LD_PRELOAD=./x.so", "NODE_OPTIONS=--require ./x.js"]
    assert argv[8:] == ["sh", "-c", "npm run build"]
    argv, root_env = as_user(["git", "status"], None, env, "/usr/bin")
    assert argv == ["git", "status"] and "LD_PRELOAD" not in root_env and root_env["PATH"] == "/usr/bin"


def test_a_folder_swapped_for_a_link_during_the_deploy_sends_root_nowhere(tmp_path):
    """The live release runs as the same user as the new one: it may swap public/ for a link to another folder
    after Mas looked. Root's removal of the repository's copy and its link then go through the folders'
    descriptors (O_NOFOLLOW): the other folder is untouched."""
    host = Host(tmp_path / "root")
    victim = tmp_path / "victim"
    (victim / "uploads").mkdir(parents=True)
    (victim / "uploads" / "precious").write_text("data")
    rel = "/srv/rel"
    host.makedirs(rel)
    os.symlink(victim, host.real(f"{rel}/public"))  # swapped in after the check
    with pytest.raises(OSError):
        host.link_beneath(rel, f"{rel}/public/uploads", "/srv/shared/public/uploads")
    assert (victim / "uploads" / "precious").read_text() == "data" and not (victim / "uploads").is_symlink()
    # inside the repository's copy, a link to elsewhere is removed, never followed
    os.unlink(host.real(f"{rel}/public"))
    host.makedirs(f"{rel}/public/uploads")
    os.symlink(victim, host.real(f"{rel}/public/uploads/escape"))
    assert host.link_beneath(rel, f"{rel}/public/uploads", "/srv/shared/public/uploads") == "removed"
    assert os.readlink(host.real(f"{rel}/public/uploads")) == "/srv/shared/public/uploads"
    assert (victim / "uploads" / "precious").read_text() == "data"
