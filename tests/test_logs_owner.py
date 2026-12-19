"""Log paths a user chose (PM2 reports them from a command run as the app's user) never make root read another
file; command lines lose their secrets."""

from __future__ import annotations

import os

from mas.host import FixtureHost
from mas.logs import get_logs
from mas.models import Manager, Service
from mas.redact import MARKER, hide_argv


def _host(tmp_path):
    root = tmp_path / "srv" / "root"
    (root / "etc").mkdir(parents=True)
    uid = os.getuid()
    (root / "etc" / "passwd").write_text(f"app:x:{uid}:{uid}::/home/app:/bin/sh\nother:x:{uid + 1}:1::/:/bin/sh\n")
    (root / "home" / "app" / ".pm2" / "logs").mkdir(parents=True)
    return FixtureHost(tmp_path / "srv"), root


def test_pm2_logs_are_read_only_from_files_of_the_app_user(tmp_path):
    host, root = _host(tmp_path)
    logs = root / "home" / "app" / ".pm2" / "logs"
    (logs / "web-out.log").write_text("started\n")
    (root / "etc" / "secret.key").write_text("TOP-SECRET\n")
    (logs / "web-err.log").symlink_to(root / "etc" / "secret.key")  # the user swapped its log for a link
    svc = Service(id="web", name="web", manager=Manager.PM2, user="app", unit="web",
                  log_paths=["/home/app/.pm2/logs/web-out.log", "/home/app/.pm2/logs/web-err.log",
                             "/etc/secret.key"])
    sources = {s.name: s for s in get_logs(host, svc, 50)}
    assert sources["/home/app/.pm2/logs/web-out.log"].lines == ["started"]
    assert sources["/home/app/.pm2/logs/web-err.log"].error and not sources["/home/app/.pm2/logs/web-err.log"].lines
    # owned by another user (root's files on a real server): refused
    svc.user = "other"
    assert all(not s.lines for s in get_logs(host, svc, 50))


def test_command_lines_lose_their_secrets():
    shown = hide_argv(["redis-server", "--requirepass", "s3cretPW1", "--port", "6379"])
    assert "s3cretPW1" not in shown and MARKER in shown and "6379" in shown
    assert "Abc123xyz" not in hide_argv(["java", "-Dspring.datasource.password=Abc123xyz", "-jar", "a.jar"])
    assert hide_argv(["node", "server.js", "--port", "3000"]) == "node server.js --port 3000"
