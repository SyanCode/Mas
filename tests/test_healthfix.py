"""One-click fixes from the Health page: only reported problems, with safeguards and backups."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost

PASSWORD = "correct horse battery"
DELETE = ["certbot", "delete", "--cert-name", "old.example.com", "--non-interactive"]


@pytest.fixture
def env(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    now = datetime.now(timezone.utc)

    def lineage(name, conf, expires):
        host.write_text(f"/etc/letsencrypt/renewal/{name}.conf", conf)
        host.write_text(f"/etc/letsencrypt/live/{name}/fullchain.pem", server._cert(name, expires).decode())
        host.write_text(f"/etc/letsencrypt/live/{name}/cert.pem", "x")

    host.symlinks.add("cert.pem")
    lineage("old.example.com", "authenticator = nginx\n", now + timedelta(days=60))
    lineage("mail.example.com", "authenticator = standalone\npre_hook = systemctl stop nginx\n"
                                "post_hook = systemctl start nginx\nfullchain = x\n", now + timedelta(days=70))
    host.write_text("/etc/letsencrypt/renewal/gone.example.com.conf", "authenticator = nginx\n")
    host.write_text("/lib/systemd/system/certbot.timer", "[Timer]\n")  # Debian's
    host._commands = {"nginx -t": {"returncode": 0}, "systemctl is-active certbot.timer": {"output": "inactive\n"},
                      **host._commands}
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(host, Config(cookie_secure=False), db, background=False)
    client = TestClient(app)
    csrf = client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]
    return client, host, db, {"X-CSRF-Token": csrf}


def fix(client, h, action, target):
    return client.post("/api/health/fix", json={"action": action, "target": target}, headers=h)


def test_checks_carry_their_fix(env):
    client, host, db, h = env
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    unused = next(c for c in checks if c["title"] == "old.example.com: not used by any enabled site")
    assert unused["action"]["id"] == "cert-delete" and unused["target"] == "old.example.com"
    assert unused["action"]["danger"] and unused["action"]["label"] == "Delete the certificate"
    assert {"cert-delete", "cert-retire", "renewal-nginx", "certbot-timer", "renewal-hook"} <= {
        c["action"]["id"] for c in checks if c["action"]}


def test_delete_an_unused_certificate(env):
    client, host, db, h = env
    # still referenced by a docker compose file: refused, nothing touched
    host._commands["grep -R *"] = {"output": f"{host.real('/opt/proxy/docker-compose.yml')}\n"}
    r = fix(client, h, "cert-delete", "old.example.com")
    assert r.status_code == 400 and "/opt/proxy/docker-compose.yml" in r.json()["detail"]
    assert not any(a[0] in ("tar", "certbot") for a in host.executed)

    # only a disabled vhost names it: a copy is kept first, then certbot deletes it
    host._commands["grep -R *"] = {"output": f"{host.real('/etc/nginx/sites-available/old')}\n"}
    host._commands["tar czf *"] = {"returncode": 0}
    host._commands[" ".join(DELETE)] = {"output": "Deleted all files"}
    r = fix(client, h, "cert-delete", "old.example.com")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] and "copy kept in" in r.json()["output"] and "sites-available/old" in r.json()["output"]
    tar = next(i for i, a in enumerate(host.executed) if a[0] == "tar")
    assert host.executed[tar][-2:] == ["live/old.example.com", "renewal/old.example.com.conf"]
    assert host.executed.index(DELETE) > tar
    assert any(e["action"] == "fix-cert-delete" and e["ok"] for e in db.history(None, 20))

    # the copy fails: nothing is deleted
    host.executed.clear()
    host._commands["tar czf *"] = {"returncode": 2, "stderr": "No space left on device"}
    r = fix(client, h, "cert-delete", "old.example.com")
    assert r.status_code == 400 and "nothing deleted" in r.json()["detail"]
    assert DELETE not in host.executed


def test_only_reported_problems_can_be_fixed(env):
    client, host, db, h = env
    for action, target in (("cert-delete", "app.example.com"), ("rm-rf", "old.example.com"),
                           ("cert-delete", "old.example.com; reboot"), ("cert-retire", "old.example.com")):
        assert fix(client, h, action, target).status_code == 400, (action, target)
    assert not any(a[0] in ("certbot", "tar") for a in host.executed)
    assert any(e["action"] == "fix-cert-delete" and not e["ok"] for e in db.history(None, 20))


def test_retire_switch_and_timer(env):
    client, host, db, h = env
    r = fix(client, h, "cert-retire", "gone.example.com")
    assert r.status_code == 200 and r.json()["ok"]
    assert not host.exists("/etc/letsencrypt/renewal/gone.example.com.conf")
    assert any(n.startswith("gone.example.com.conf.") for n in host.listdir("/root/letsencrypt-retired"))
    assert fix(client, h, "cert-retire", "gone.example.com").status_code == 400  # fixed: not reported anymore

    # the test renewal fails: the file is put back as it was
    conf = "/etc/letsencrypt/renewal/mail.example.com.conf"
    before = host.read_text(conf)
    host._commands["certbot renew --cert-name mail.example.com *"] = {"returncode": 1, "stderr": "Challenge failed"}
    r = fix(client, h, "renewal-nginx", "mail.example.com")
    assert r.status_code == 200 and not r.json()["ok"] and "restored" in r.json()["output"]
    assert host.read_text(conf) == before
    host._commands["certbot renew --cert-name mail.example.com *"] = {"output": "simulated renewal succeeded"}
    assert fix(client, h, "renewal-nginx", "mail.example.com").json()["ok"]
    assert host.read_text(conf) == "authenticator = nginx\nfullchain = x\n"
    assert any(".mas-bak-" in n for n in host.listdir("/etc/letsencrypt/renewal"))

    host._commands["systemctl enable --now certbot.timer"] = {"returncode": 0}
    assert fix(client, h, "certbot-timer", "certbot.timer").json()["ok"]


def test_swap_file_on_a_small_server(env):
    client, host, db, h = env
    host.write_text("/proc/meminfo", "MemTotal:  2000000 kB\nMemAvailable: 300000 kB\nSwapTotal: 0 kB\n")
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    swap = next(c for c in checks if c["category"] == "memory")
    assert swap["level"] == "warning" and swap["action"]["id"] == "swap-create" and "1.9 GB" in swap["title"]

    host._commands["df -Pm /"] = {"output": "Filesystem 1M-blocks Used Available Use% Mounted on\n/dev/vda1 20000 "
                                            "18500 1500 93% /\n"}
    r = fix(client, h, "swap-create", "swapfile")
    assert r.status_code == 400 and "not enough disk space" in r.json()["detail"]  # 2 GB stay free

    host._commands["df -Pm /"]["output"] = ("Filesystem 1M-blocks Used Available Use% Mounted on\n"
                                            "/dev/vda1 20000 5000 15000 25% /\n")
    host._commands["systemd-run *"] = {"output": "NAME      TYPE SIZE USED PRIO\n/swapfile file   2G   0B   -2\n"}
    r = fix(client, h, "swap-create", "swapfile")
    assert r.status_code == 200 and r.json()["ok"], r.json()
    run = next(a for a in host.executed if a[0] == "systemd-run")
    assert run[-3:-1] == ["bash", "-c"] and "fallocate -l 2048M /swapfile" in run[-1]
    assert "vm.swappiness = 10" in run[-1] and "WantedBy=swap.target" in run[-1]

    # swap on, or a big server: nothing to report
    host.write_text("/proc/meminfo", "MemTotal:  2000000 kB\nSwapTotal: 2097148 kB\n")
    assert not [c for c in client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
                if c["category"] == "memory"]
    host.write_text("/proc/meminfo", "MemTotal: 16000000 kB\nSwapTotal: 0 kB\n")
    assert not [c for c in client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
                if c["category"] == "memory"]


def test_doctor_fix_applies_the_safe_fixes_from_the_command_line(tmp_path):
    import json as json_mod

    from typer.testing import CliRunner

    from mas.cli import app as cli_app
    root = server.build(tmp_path / "srv")
    host = FixtureHost(root)
    host.write_text("/proc/meminfo", "MemTotal:  2000000 kB\nMemAvailable: 300000 kB\nSwapTotal: 0 kB\n")
    commands_file = root / "commands.json"
    commands = json_mod.loads(commands_file.read_text()) if commands_file.exists() else {}
    commands.update({"nginx -t": {"returncode": 0},
                     "df -Pm /": {"output": "Filesystem 1M-blocks Used Available Use% Mounted on\n"
                                            "/dev/vda1 20000 5000 15000 25% /\n"},
                     "systemd-run *": {"output": "/swapfile file 2G 0B -2\n"}})
    commands_file.write_text(json_mod.dumps(commands))
    base = ["--fixture", str(root), "--db", str(tmp_path / "mas.db"), "doctor", "--no-dns"]
    runner = CliRunner()
    r = runner.invoke(cli_app, [*base, "--fix"], input="n\n", env={"COLUMNS": "200"})
    assert "Create a swap file — swapfile" in r.output and "✓ Create a swap file" not in r.output  # declined
    r = runner.invoke(cli_app, [*base, "--fix", "--yes"], env={"COLUMNS": "200"})
    assert "✓ Create a swap file (swapfile)" in r.output and "Checking again" in r.output, r.output


def test_localtime_folder_and_old_openrc_variables_have_their_fix(env):
    client, host, db, h = env
    host.makedirs("/etc/localtime")
    host._commands["systemd-run *"] = {"returncode": 0}
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    lt = next(c for c in checks if c["title"] == "/etc/localtime is a folder")
    assert lt["action"]["id"] == "localtime-fix" and not lt["action"]["danger"]
    host.write_text("/etc/localtime/stray", "x")  # not what Docker leaves: a person looks first
    assert "holds files" in fix(client, h, "localtime-fix", "localtime").json()["detail"]
    host.real("/etc/localtime/stray").unlink()
    r = fix(client, h, "localtime-fix", "localtime")
    assert r.status_code == 200 and r.json()["ok"]
    run = next(a for a in host.executed if a[0] == "systemd-run")
    assert run[-1].startswith("rmdir /etc/localtime && ")

    # OpenRC: apps whose variables file predates the _masenv_ prefix are deployed again
    host.real("/run/systemd/system").rmdir()  # the fixture's systemd is not PID 1 anymore
    host._init = None
    for path in ("/run/openrc/softlevel", "/sbin/openrc-run"):
        host.write_text(path, "default")
    db.create_app("shop", name="shop", repo="acme/shop", branch="main", type="node", port=7300, installation_id=1)
    host.write_text("/etc/mas/apps/shop.env.sh", "API='1'\n")
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    old = next(c for c in checks if c["category"] == "security" and c["action"])
    assert old["action"]["id"] == "apps-redeploy"
    r = fix(client, h, "apps-redeploy", "openrc-env")
    assert r.status_code == 200 and "shop" in r.json()["output"], r.json()
    assert db.list_releases("shop", 1)[0]["actor"] == "health"


def test_idle_api_tokens_are_reported_and_revoked(env):
    import time

    client, host, db, h = env
    uid = db.get_user("admin")["id"]
    old = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat(timespec="seconds")
    for name in ("old-ci", "never", "fresh", "expired"):
        db.create_api_token(name, auth.hash_token(auth.new_api_token()), uid, "read",
                            time.time() - 10 if name == "expired" else None)
    tid = {t["name"]: t["id"] for t in db.list_api_tokens()}
    with db.tx() as c:
        c.execute("UPDATE api_tokens SET created_at = ? WHERE name != 'fresh'", (old,))
        c.execute("UPDATE api_tokens SET last_used = ? WHERE name = 'old-ci'", (old,))
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    idle = next(c for c in checks if c["title"] == "API tokens unused for 60 days")
    assert idle["action"]["id"] == "tokens-revoke-idle" and idle["action"]["danger"]
    assert "old-ci" in idle["detail"] and "never used" in idle["detail"]
    assert "fresh" not in idle["detail"] and "expired" not in idle["detail"]

    # an API token cannot revoke tokens through the Health page
    tok = auth.new_api_token()
    db.create_api_token("agent", auth.hash_token(tok), uid, "write")
    r = TestClient(client.app).post("/api/health/fix", json={"action": "tokens-revoke-idle", "target": "idle"},
                                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403
    for action in ("ssh-root-keys-only", "nginx-systemd", "cert-delete"):  # every risky fix: a person confirms it
        r = TestClient(client.app).post("/api/health/fix", json={"action": action, "target": "x"},
                                        headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 403, action

    r = fix(client, h, "tokens-revoke-idle", "idle")
    assert r.status_code == 200 and r.json()["ok"], r.text
    left = {t["name"] for t in db.list_api_tokens()}
    assert left == {"fresh", "expired", "agent"} and str(tid["old-ci"]) in r.json()["output"]
    assert fix(client, h, "tokens-revoke-idle", "idle").status_code == 400  # nothing left to revoke


def test_administrators_without_two_factor_are_reported(env):
    import pyotp  # noqa: F401  (2FA secrets come from pyotp)

    client, host, db, h = env
    db.create_user("editor1", auth.hash_password(PASSWORD), role="editor")
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    bare = next(c for c in checks if c["title"] == "Administrator accounts without two-factor authentication")
    assert bare["level"] == "warning" and "admin" in bare["detail"] and "editor1" not in bare["detail"]
    db.update_user(db.get_user("admin")["id"], totp_secret=auth.new_totp_secret())
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    assert not any(c["title"] == "Administrator accounts without two-factor authentication" for c in checks)


def test_a_firewall_that_blocks_the_web_ports_is_reported_and_opened(env):
    from mas.health import _ufw_allows
    client, host, db, h = env
    host.write_text("/usr/bin/firewall-cmd", "")
    host.makedirs("/run/firewalld")
    host.write_text("/run/firewalld/firewalld.pid", "1")
    zone = "public (active)\n  interfaces: eth0\n  services: ssh dhcpv6-client\n  ports: 443/tcp\n"
    host._commands = {"firewall-cmd --state": {"output": "running\n"}, "firewall-cmd --list-all": {"output": zone},
                      "firewall-cmd --permanent *": {"output": "success"}, "firewall-cmd --reload": {"output": "success"},
                      **host._commands}
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    fw = next(c for c in checks if c["title"].startswith("The firewall blocks"))
    assert fw["title"] == "The firewall blocks the web port 80" and fw["action"]["id"] == "firewall-open-web"
    r = fix(client, h, "firewall-open-web", "firewalld")
    assert r.status_code == 200 and r.json()["ok"], r.json()
    assert ["firewall-cmd", "--permanent", "--add-service=http", "--add-service=https"] in host.executed
    assert ["firewall-cmd", "--reload"] in host.executed
    assert not any("--zone=" in " ".join(a) for a in host.executed)  # no default route: the default zone
    # the zone of the interface the default route leaves by is the one opened
    host._commands = {"ip route show default": {"output": "default via 10.0.0.1 dev eth0 proto dhcp\n"},
                      "firewall-cmd --get-zone-of-interface=eth0": {"output": "external\n"},
                      "firewall-cmd --list-all --zone=external": {"output": zone}, **host._commands}
    fw = next(c for c in client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
              if c["title"].startswith("The firewall blocks"))
    assert "--zone=external" in fw["fix"]
    assert fix(client, h, "firewall-open-web", "firewalld").json()["ok"]
    assert ["firewall-cmd", "--permanent", "--zone=external", "--add-service=http", "--add-service=https"] in host.executed
    host._commands["firewall-cmd --list-all --zone=external"] = {"output": zone.replace("ssh", "ssh http https")}
    # once open, nothing is reported (and the fix is refused)
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    assert not any(c["title"].startswith("The firewall blocks") for c in checks)
    assert fix(client, h, "firewall-open-web", "firewalld").status_code != 200

    # ufw: the usual ways of allowing the web ports
    status = "Status: active\n\nTo                         Action      From\n--                         ------      ----\n"
    assert _ufw_allows(status + "Nginx Full                 ALLOW       Anywhere\n", "443")
    assert _ufw_allows(status + "80,443/tcp                 ALLOW       Anywhere\n", "80")
    assert _ufw_allows(status + "80/tcp (v6)                ALLOW       Anywhere (v6)\n", "80")
    assert _ufw_allows(status + "1:1000/tcp                 ALLOW       Anywhere\n", "443")
    assert not _ufw_allows(status + "22/tcp                     ALLOW       Anywhere\n", "80")
    assert not _ufw_allows(status + "80/udp                     ALLOW       Anywhere\n", "80")
    assert not _ufw_allows(status + "8080/tcp                   ALLOW       Anywhere\n", "80")
    assert not _ufw_allows(status + "80/tcp                     DENY        Anywhere\n", "80")


def test_http3_blocked_by_the_firewall_is_reported_and_opened(env):
    from mas.health import _ufw_allows
    client, host, db, h = env
    host.write_text("/usr/sbin/ufw", "")
    host.makedirs("/etc/ufw")
    host.write_text("/etc/ufw/ufw.conf", "ENABLED=yes\n")
    status = ("Status: active\n\nTo                         Action      From\n--                         ------      ----\n"
              "Nginx Full                 ALLOW       Anywhere\n")
    host._commands = {"ufw status": {"output": status}, "systemd-run *": {"returncode": 0, "output": "Rule added"},
                      **host._commands}
    titles = lambda: [c for c in client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]  # noqa: E731
                      if c["title"] == "HTTP/3 is blocked by the firewall"]
    assert titles() == []  # Mas does not serve HTTP/3 here: UDP 443 closed is not a problem
    host.makedirs("/etc/nginx/conf.d")
    host.write_text("/etc/nginx/conf.d/mas-default-tls.conf", "server {\n    listen 443 quic reuseport default_server;\n}\n")
    [check] = titles()
    assert check["level"] == "info" and check["fix"] == "sudo ufw allow 443/udp"
    r = fix(client, h, "firewall-open-http3", "ufw")
    assert r.status_code == 200 and r.json()["ok"], r.json()
    assert ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "ufw", "allow", "443/udp"] in host.executed
    host._commands["ufw status"] = {"output": status + "443/udp                    ALLOW       Anywhere\n"}
    assert titles() == []
    assert _ufw_allows(status + "443                        ALLOW       Anywhere\n", "443", "udp")
    assert not _ufw_allows(status, "443", "udp")  # the Nginx profiles are TCP only
    assert not _ufw_allows("1:1000/udp                 ALLOW       Anywhere\n", "443", "tcp")


def test_restart_needed_and_automatic_security_updates(env):
    from mas.health import reboot_needed
    client, host, db, h = env
    # a newer kernel of the same kind is installed; another kind (-cloud-) does not count
    for k in ("6.1.0-28-amd64", "6.1.0-30-amd64", "6.12.0-1-cloud-amd64"):
        host.makedirs(f"/lib/modules/{k}")
    host._commands = {"uname -r": {"output": "6.1.0-28-amd64\n"}, **host._commands}
    assert reboot_needed(host) == "kernel 6.1.0-30-amd64 is installed, 6.1.0-28-amd64 still runs"
    host._commands["uname -r"] = {"output": "6.1.0-30-amd64\n"}
    assert reboot_needed(host) is None
    host.write_text("/run/reboot-required", "")
    host.write_text("/run/reboot-required.pkgs", "libc6\nlinux-image-6.1.0-31-amd64\nlibc6\n")
    assert reboot_needed(host) == "updated packages ask for it (libc6, linux-image-6.1.0-31-amd64)"
    host.write_text("/.dockerenv", "")  # in a container, the kernel is not this system's
    assert reboot_needed(host) is None

    # Debian without unattended-upgrades: reported, and turned on through systemd-run
    host.write_text("/etc/os-release", 'ID=debian\nVERSION_ID="13"\n')
    host.makedirs("/run/systemd/system")
    host._commands = {"apt-config dump *": {"output": ""}, "systemd-run *": {"returncode": 0, "output": "ok"},
                      **host._commands}
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    auto = next(c for c in checks if c["title"] == "Security updates are not installed automatically")
    assert auto["action"]["id"] == "updates-auto" and "unattended-upgrades" in auto["fix"]
    r = fix(client, h, "updates-auto", "debian")
    assert r.status_code == 200 and r.json()["ok"], r.json()
    run = next(a for a in host.executed if a[0] == "systemd-run")
    assert "unattended-upgrades" in run[-1] and "20auto-upgrades" in run[-1]
    host.write_text("/usr/bin/unattended-upgrade", "")
    host._commands["apt-config dump *"] = {"output": 'APT::Periodic::Unattended-Upgrade "1";\n'}
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    assert not any(c["title"] == "Security updates are not installed automatically" for c in checks)
    assert fix(client, h, "updates-auto", "debian").status_code != 200

    # Fedora: dnf5-automatic counts only when it applies the updates
    from mas.health import auto_updates
    host._commands = {"systemctl is-enabled dnf5-automatic.timer": {"output": "enabled\n"},
                      "systemctl is-enabled *": {"output": "disabled\n", "returncode": 1}, **host._commands}
    assert auto_updates(host, "rhel") is False
    host.write_text("/etc/dnf/dnf5-plugins/automatic.conf", "[commands]\nupgrade_type = security\napply_updates = yes\n")
    assert auto_updates(host, "rhel") is True
    assert auto_updates(host, "arch") is None
    # openSUSE: os-update.timer; Alpine: a nightly apk upgrade in crond's daily folder
    assert auto_updates(host, "suse") is False  # disabled, as every timer above
    host._commands = {"systemctl is-enabled os-update.timer": {"output": "enabled\n"}, **host._commands}
    assert auto_updates(host, "suse") is True
    assert auto_updates(host, "alpine") is False
    host.write_text("/etc/periodic/daily/mas-apk-upgrade", "#!/bin/sh\napk update --quiet && apk upgrade --quiet\n")
    assert auto_updates(host, "alpine") is True
    from mas.healthfix import AUTO_UPDATES_SCRIPTS
    assert "UPDATE_CMD=%s\\nREBOOT_CMD=none" in AUTO_UPDATES_SCRIPTS["suse"]  # never a restart of its own
    assert "rc-update add crond default" in AUTO_UPDATES_SCRIPTS["alpine"]


def test_a_clock_nothing_keeps_on_time(env):
    from mas.health import check_clock
    client, host, db, h = env
    host.makedirs("/run/systemd/system")
    show = "Timezone=Etc/UTC\nCanNTP=yes\nNTP=no\nNTPSynchronized=no\n"
    host._commands = {"timedatectl show": {"output": show}, "timedatectl set-ntp true": {"returncode": 0},
                      **host._commands}
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    clock = next(c for c in checks if c["title"] == "The clock is not kept on time")
    assert clock["action"]["id"] == "clock-ntp"
    assert fix(client, h, "clock-ntp", "ntp").json()["ok"]
    assert ["timedatectl", "set-ntp", "true"] in host.executed
    host._commands["timedatectl show"] = {"output": show.replace("CanNTP=yes", "CanNTP=no")}
    [c] = check_clock(host)
    assert c.action is None and "chrony" in c.fix  # nothing to turn on: install one first
    host._commands["timedatectl show"] = {"output": show.replace("NTP=no", "NTP=yes")}
    assert check_clock(host) == []
    host._commands["timedatectl show"] = {"output": show}
    host.write_text("/run/systemd/container", "docker")  # a container's clock is the host's
    assert check_clock(host) == []


def test_a_clock_nothing_keeps_on_time_on_openrc(env):
    from mas.health import check_clock
    client, host, db, h = env
    host.real("/run/systemd/system").rmdir()  # an OpenRC server, not the fixture's systemd
    host.write_text("/sbin/openrc-run", "")
    host.write_text("/etc/init.d/ntpd", "")  # busybox's, on Alpine
    host._commands = {"rc-update show default": {"output": "   networking | default\n        crond | default\n"},
                      "rc-update add ntpd default": {"returncode": 0}, "rc-service ntpd start": {"returncode": 0},
                      **host._commands}
    [c] = check_clock(host)
    assert c.action == "clock-ntp" and c.fix == "sudo rc-update add ntpd default && sudo rc-service ntpd start"
    assert fix(client, h, "clock-ntp", "ntp").json()["ok"]
    assert ["rc-update", "add", "ntpd", "default"] in host.executed and ["rc-service", "ntpd", "start"] in host.executed
    host._commands["rc-update show default"] = {"output": "   networking | default\n         ntpd | default\n"}
    assert check_clock(host) == []
    host._commands["rc-update show default"] = {"output": "   networking | default\n"}
    host.remove("/etc/init.d/ntpd")
    [c] = check_clock(host)
    assert c.action is None and "apk add chrony" in c.fix  # nothing to turn on: install one first


def test_root_signing_in_over_ssh_with_a_password(env):
    from mas.health import check_ssh
    client, host, db, h = env
    conf = "port 22\npermitrootlogin yes\npasswordauthentication yes\n"
    host._commands = {"sshd -T": {"output": conf}, "systemd-run *": {"returncode": 0, "output": "ok"},
                      **host._commands}
    host.write_text("/etc/ssh/sshd_config", "Include /etc/ssh/sshd_config.d/*.conf\nPort 22\n")
    title = "Root can sign in over SSH with a password"
    # no key for root yet: reported, but no button that could lock the owner out
    ssh = next(c for c in client.get("/api/health/checks", params={"refresh": 1}).json()["checks"] if c["title"] == title)
    assert ssh["action"] is None and "ssh-copy-id" in ssh["fix"]
    assert fix(client, h, "ssh-root-keys-only", "root").status_code != 200

    host.write_text("/root/.ssh/authorized_keys", "# mine\nssh-ed25519 AAAAC3Nza me@laptop\n")
    ssh = next(c for c in client.get("/api/health/checks", params={"refresh": 1}).json()["checks"] if c["title"] == title)
    assert ssh["action"]["id"] == "ssh-root-keys-only"
    r = fix(client, h, "ssh-root-keys-only", "root")
    assert r.status_code == 200 and r.json()["ok"], r.json()
    run = next(a for a in host.executed if a[0] == "systemd-run")
    assert "PermitRootLogin prohibit-password" in run[-1] and "sshd -t" in run[-1]

    sockets = __import__("mas.collectors.ports", fromlist=["x"]).ListeningSocket
    sshd = [sockets(22, "0.0.0.0", "sshd")]
    host._commands["sshd -T"] = {"output": conf.replace("permitrootlogin yes", "permitrootlogin prohibit-password")}
    assert check_ssh(host, sshd) == []
    host._commands["sshd -T"] = {"output": conf.replace("passwordauthentication yes", "passwordauthentication no")}
    assert check_ssh(host, sshd) == []
    host._commands["sshd -T"] = {"output": conf}
    assert check_ssh(host, []) == []  # no sshd listening: nothing to say
    host.write_text("/etc/ssh/sshd_config", "Port 22\n")  # an old sshd without the folder of extra files
    [c] = check_ssh(host, sshd)
    assert c.action is None


def test_a_disk_almost_full_is_reported_and_cleaned(env, monkeypatch):
    from mas import health
    client, host, db, h = env
    usage = {"/": (100 * 2 ** 30, 50 * 2 ** 30, 1000, 900)}
    monkeypatch.setattr(health, "disk_usage", lambda host, path: usage.get(path))
    host._commands = {"systemd-run *": {"returncode": 0, "output": "apt: package cache emptied\nfreed on /: 812 MB"},
                      **host._commands}
    assert health.check_disk(host) == []
    usage["/"] = (100 * 2 ** 30, 7 * 2 ** 30, 1000, 900)
    [c] = health.check_disk(host)
    assert c.level == "warning" and "93%" in c.title and c.action == "disk-cleanup"
    usage["/"] = (100 * 2 ** 30, 3 * 2 ** 30, 1000, 900)
    assert health.check_disk(host)[0].level == "error"
    r = fix(client, h, "disk-cleanup", "root")
    assert r.status_code == 200 and "812 MB" in r.json()["output"], r.json()
    script = next(a for a in host.executed if a[0] == "systemd-run")[-1]
    assert "journalctl --vacuum-time=30d" in script and "image prune" in script and "volume" not in script
    usage["/"] = (8 * 2 ** 30, 900 * 2 ** 20, 1000, 900)  # a small disk: 89%, but under the 1 GB a deploy needs
    [c] = health.check_disk(host)
    assert c.level == "error" and "Deploys are refused" in c.detail
    usage["/"] = (100 * 2 ** 30, 50 * 2 ** 30, 1000, 40)  # space left, but no inode
    [c] = health.check_disk(host)
    assert "inodes" in c.detail and c.action is None
    usage["/"] = (100 * 2 ** 30, 50 * 2 ** 30, 1000, 900)
    assert fix(client, h, "disk-cleanup", "root").status_code != 200  # not reported anymore


def test_restarting_nginx_stops_only_the_hosts_own_nginx(tmp_path):
    import os
    from mas.healthfix import HealthFixer
    from mas.host import Host

    def proc(pid, comm, ppid, uid, ns="pid:[4026531836]", nested=False):
        d = tmp_path / "proc" / str(pid)
        (d / "ns").mkdir(parents=True)
        (d / "comm").write_text(comm + "\n")
        nspid = f"{pid}\t1" if nested else str(pid)
        (d / "status").write_text(f"Name:\t{comm}\nPPid:\t{ppid}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nNSpid:\t{nspid}\n")
        os.symlink(ns, d / "ns" / "pid")

    proc(1, "systemd", 0, 0)
    proc(100, "nginx", 1, 0)  # the stray master
    proc(101, "nginx", 100, 33)  # its worker (www-data)
    proc(200, "nginx", 150, 0, ns="pid:[4026532999]")  # inside a container: another pid namespace
    proc(300, "nginx", 1, 1001)  # an app user's own nginx
    proc(400, "nginx", 390, 0, nested=True)  # a container whose namespace link looks the same (seen on gVisor)
    (tmp_path / "proc" / "self").symlink_to("1")
    fixer = HealthFixer(Host(str(tmp_path)), Config(), tmp_path / "backups", lambda: "", None)
    assert fixer._stray_nginx() == [100, 101]


def test_old_copies_kept_by_restores_are_reported_and_removed_on_request(env):
    import os
    import time
    client, host, db, h = env
    old_t = time.time() - 40 * 86400
    host.write_text("/srv/mas/stacks/mc/data.before-restore-20261101-030000/world/level.dat", "old")
    host.write_text("/srv/mas/stacks/mc/data.before-restore/world/level.dat", "latest")  # never listed
    host.write_text("/srv/mas/stacks/mc/data.before-restore-20261215-030000/world/level.dat", "recent")
    host.write_text("/etc/mas/secret.key.before-restore-20261001-120000", "k")
    host.write_text("/srv/mas/apps/web/shared.before-restore-20261002-030000/uploads/a.png", "kept folder")
    for p in ("/srv/mas/stacks/mc/data.before-restore-20261101-030000", "/srv/mas/stacks/mc/data.before-restore",
              "/etc/mas/secret.key.before-restore-20261001-120000",
              "/srv/mas/apps/web/shared.before-restore-20261002-030000"):
        os.utime(host.real(p), (old_t, old_t))
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    found = next(c for c in checks if c["action"] and c["action"]["id"] == "restore-copies-clean")
    assert "20261101" in found["detail"] and "20261001" in found["detail"] and "20261215" not in found["detail"]
    r = fix(client, h, "restore-copies-clean", "old")
    assert r.status_code == 200, r.text
    assert not host.exists("/srv/mas/stacks/mc/data.before-restore-20261101-030000")
    assert not host.exists("/etc/mas/secret.key.before-restore-20261001-120000")
    assert not host.exists("/srv/mas/apps/web/shared.before-restore-20261002-030000")
    assert host.exists("/srv/mas/stacks/mc/data.before-restore") and host.exists(
        "/srv/mas/stacks/mc/data.before-restore-20261215-030000")


def test_folders_of_removed_apps_are_reported_a_month_later_and_removed_on_request(env):
    client, host, db, h = env
    host.write_text("/srv/mas/apps/blog.removed-20261001-120000/shared/.env", "old")
    host.write_text("/srv/mas/stacks/vault.removed-20261102-080000-2/data/db.sqlite", "old")
    host.write_text("/srv/mas/apps/shop.removed-20261215-120000/shared/.env", "recent")  # kept: under a month
    host.write_text("/srv/mas/apps/notes.removed-20260101-000000", "a file, not a folder")
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    found = next(c for c in checks if c["action"] and c["action"]["id"] == "removed-folders-clean")
    assert "blog.removed" in found["detail"] and "vault.removed" in found["detail"]
    assert "shop.removed" not in found["detail"] and "notes.removed" not in found["detail"]
    r = fix(client, h, "removed-folders-clean", "old")
    assert r.status_code == 200, r.text
    assert not host.exists("/srv/mas/apps/blog.removed-20261001-120000")
    assert not host.exists("/srv/mas/stacks/vault.removed-20261102-080000-2")
    assert host.exists("/srv/mas/apps/shop.removed-20261215-120000/shared/.env")
    assert host.exists("/srv/mas/apps/notes.removed-20260101-000000")


def test_a_renewal_test_asks_the_authority_that_gave_the_certificate(tmp_path):
    from mas.healthfix import HealthFixer
    from mas.host import Host
    host = Host(str(tmp_path))
    fixer = HealthFixer(host, Config(), tmp_path / "backups", lambda: "", None)
    host.write_text("/etc/letsencrypt/renewal/a.example.com.conf", "[renewalparams]\nserver = "
                    "https://acme-v02.api.letsencrypt.org/directory\n")
    host.write_text("/etc/letsencrypt/renewal/b.example.com.conf", "[renewalparams]\nserver = "
                    "https://ca.internal.example/acme/acme/directory\n")
    assert "--server" not in fixer._dry_run("a.example.com")  # --dry-run alone: Let's Encrypt's test server
    argv = fixer._dry_run("b.example.com")
    assert argv[-2:] == ["--server", "https://ca.internal.example/acme/acme/directory"]


def test_renewal_hook_and_the_timer_of_each_distribution(env):
    from mas import renewal
    client, host, db, h = env
    # the hook that reloads nginx after a renewal: reported, then added in one click
    assert fix(client, h, "renewal-hook", "certbot").json()["ok"]
    hook = host.read_text(renewal.HOOK)
    assert "systemctl reload" in hook and "rc-service" in hook and hook.startswith("#!/bin/sh")
    assert oct(host.real(renewal.HOOK).stat().st_mode & 0o777) == "0o755"
    titles = [c["title"] for c in client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]]
    assert "nginx is not reloaded after a renewal" not in titles
    # Fedora, RHEL, Arch: certbot-renew.timer, off by default: the check names it, the fix turns it on
    host.remove("/lib/systemd/system/certbot.timer")
    host.write_text("/usr/lib/systemd/system/certbot-renew.timer", "[Timer]\n")
    host._commands["systemctl is-active certbot-renew.timer"] = {"output": "inactive\n"}
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    timer = next(c for c in checks if c["action"] and c["action"]["id"] == "certbot-timer")
    assert timer["title"] == "certbot-renew.timer is not active" and timer["target"] == "certbot-renew.timer"
    host._commands["systemctl enable --now certbot-renew.timer"] = {"returncode": 0}
    assert fix(client, h, "certbot-timer", "certbot-renew.timer").json()["ok"]
    assert ["systemctl", "enable", "--now", "certbot-renew.timer"] in host.executed


def test_without_a_timer_mas_renews_twice_a_day(env):
    from mas import renewal
    client, host, db, h = env
    host.remove("/lib/systemd/system/certbot.timer")  # openSUSE, or Alpine with OpenRC: nothing renews
    host._commands["certbot renew --non-interactive --quiet"] = {"returncode": 1, "stderr": "rate limited"}
    assert renewal.tick(db, host, now=1_000_000) == {"ok": False, "detail": "rate limited"}
    assert host.exists(renewal.HOOK)  # and the hook is in place
    assert renewal.tick(db, host, now=1_000_000 + 3600) is None  # not again within 12 hours
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    failed = next(c for c in checks if c["title"] == "The automatic renewal failed")
    assert failed["level"] == "error" and "rate limited" in failed["detail"]
    host._commands["certbot renew --non-interactive --quiet"] = {"returncode": 0}
    assert renewal.tick(db, host, now=1_000_000 + renewal.EVERY) == {"ok": True}
    titles = [c["title"] for c in client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]]
    assert "The automatic renewal failed" not in titles
    # a distribution timer: Mas leaves the renewals to it
    host.write_text("/lib/systemd/system/certbot.timer", "[Timer]\n")
    host._commands["systemctl is-enabled certbot.timer"] = {"output": "enabled\n"}
    host._commands["systemctl is-active certbot.timer"] = {"output": "inactive\n"}  # enabled, never started
    host._commands["systemctl enable --now certbot.timer"] = {"returncode": 0}
    host.executed.clear()
    assert renewal.tick(db, host, now=1_000_000 + 3 * renewal.EVERY) is None
    assert ["systemctl", "enable", "--now", "certbot.timer"] in host.executed
    assert not any(a[:2] == ["certbot", "renew"] for a in host.executed)


def test_the_logs_of_nginx_rotate_every_day(env):
    from mas.health import check_logrotate
    client, host, db, h = env
    host.makedirs("/var/log/nginx")
    host.remove("/usr/sbin/logrotate")
    # no logrotate, or none for nginx: Mas rotates the logs itself (mas.logrotation)
    assert [(c.level, c.title) for c in check_logrotate(host)] == [("info", "Mas rotates the logs of nginx")]
    assert "not installed" in check_logrotate(host)[0].detail
    host.write_text("/usr/sbin/logrotate", "")
    assert "No logrotate rule" in check_logrotate(host)[0].detail and check_logrotate(host)[0].level == "info"
    host.write_text("/etc/logrotate.d/nginx", "/var/log/nginx/*.log {\n daily\n}\n")
    # Arch: logrotate.timer off
    host.write_text("/usr/lib/systemd/system/logrotate.timer", "[Timer]\n")
    host._commands["systemctl is-active logrotate.timer"] = {"output": "inactive\n"}
    off = check_logrotate(host)
    assert off[0].action == "logrotate-daily" and off[0].target == "logrotate.timer"
    host._commands["systemctl enable --now logrotate.timer"] = {"returncode": 0}
    assert fix(client, h, "logrotate-daily", "logrotate.timer").json()["ok"]
    host._commands["systemctl is-active logrotate.timer"] = {"output": "active\n"}
    assert check_logrotate(host) == []
    # a cron.daily script: cron runs it
    host._commands["systemctl is-active logrotate.timer"] = {"output": "inactive\n"}
    host.write_text("/etc/cron.daily/logrotate", "#!/bin/sh\n")
    assert check_logrotate(host) == []



def test_apps_written_before_the_new_sandbox_are_offered_a_redeploy(tmp_path):
    from mas.health import check_platform
    from mas.healthfix import HealthFixer
    host = FixtureHost(tmp_path / "root")
    host.write_text("/etc/systemd/system/mas-app-shop.service", "[Service]\nNoNewPrivileges=yes\n")
    host.write_text("/etc/systemd/system/mas-app-shop.2.service", "[Service]\nNoNewPrivileges=yes\n")
    host.write_text("/etc/systemd/system/mas-app-blog.service", "[Service]\nProtectProc=invisible\n")
    [check] = [c for c in check_platform(host) if c.target == "systemd-units"]
    assert check.level == "info" and check.detail.startswith("shop:") and check.action == "apps-redeploy"
    queued = []
    fixer = HealthFixer(host, Config(), tmp_path / "backups", lambda apps: queued.extend(apps) or "queued", None)
    assert fixer._apps_redeploy("systemd-units")["ok"] and queued == ["shop"]


def test_podman_services_are_started_again_at_boot(env, monkeypatch):
    from mas import health, platform
    client, host, db, h = env
    real = platform.detect
    monkeypatch.setattr(platform, "detect", lambda hst: real(hst).__class__(**{**real(hst).__dict__,
                                                                              "container_engine": "podman", "init": "systemd"}))
    assert health.check_podman_restart(host, db) == []  # no ready-made service: nothing to start
    db.create_app("mail", name="mail", repo="", branch="", type="unknown", mode="stack", stack="{}")
    host._commands = {"systemctl is-enabled podman-restart.service": {"output": "disabled\n", "returncode": 1},
                      "systemd-run *": {"output": "podman-restart.service: enabled"}, **host._commands}
    [c] = health.check_podman_restart(host, db)
    assert c.action == "podman-restart" and "it is off" in c.detail
    r = fix(client, h, "podman-restart", "podman-restart.service")
    assert r.status_code == 200 and r.json()["ok"], r.json()
    script = next(a for a in host.executed if a[0] == "systemd-run")[-1]
    assert "restart-policy=unless-stopped" in script and health.PODMAN_RESTART_DROPIN in script
    host._commands["systemctl is-enabled podman-restart.service"] = {"output": "enabled\n"}
    host.write_text(health.PODMAN_RESTART_DROPIN, "[Service]\n")
    assert health.check_podman_restart(host, db) == []


def test_a_service_whose_ports_the_firewall_blocks_is_reported_and_opened(env):
    import json as _json
    client, host, db, h = env
    db.create_app("mc", name="mc", repo="", branch="", type="docker", mode="stack")
    db.update_app("mc", current_release=1,
                  stack=_json.dumps({"template": "minecraft", "options": {}, "ports": {"game": 25565}}))
    db.create_app("bed", name="bed", repo="", branch="", type="docker", mode="stack")
    db.update_app("bed", current_release=1, stack=_json.dumps({"template": "custom", "options": {
        "image": "x/y", "public_ports": "19132:19132/udp, 8081:80"}, "ports": {"custom-19132": 19132, "custom-8081": 8081}}))
    host.write_text("/usr/bin/ufw", "")
    host.write_text("/etc/ufw/ufw.conf", "ENABLED=yes\n")
    status = ("Status: active\n\nTo                         Action      From\n--                         ------      ----\n"
              "80,443/tcp                 ALLOW       Anywhere\n8081/tcp                   ALLOW       Anywhere\n")
    host._commands = {"ufw status": {"output": status}, "systemd-run *": {"output": "Rule added"}, **host._commands}

    def reported():
        return {c["target"]: c for c in client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
                if c.get("action") and c["action"]["id"] == "firewall-open-ports"}
    # Docker publishes ports with NAT rules ahead of the firewall: by default nothing is blocked
    assert reported() == {}
    host.write_text("/etc/docker/daemon.json", '{"iptables": true}')
    assert reported() == {}
    # told not to touch iptables, Docker serves them through docker-proxy, which the firewall filters
    host.write_text("/etc/docker/daemon.json", '{"iptables": false, "log-driver": "journald"}')
    checks = reported()
    assert set(checks) == {"mc", "bed"}
    assert "25565/tcp" in checks["mc"]["detail"] and checks["bed"]["fix"] == "sudo ufw allow 19132/udp"
    r = fix(client, h, "firewall-open-ports", "bed")
    assert r.status_code == 200 and r.json()["ok"], r.json()
    assert ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "ufw", "allow", "19132/udp"] in host.executed
    assert not any("8081" in " ".join(a) for a in host.executed)  # already open: not touched
    assert fix(client, h, "firewall-open-ports", "nope").status_code != 200


IPTABLES_RHEL = """-P INPUT ACCEPT
-P FORWARD ACCEPT
-P OUTPUT ACCEPT
-A INPUT -m state --state RELATED,ESTABLISHED -j ACCEPT
-A INPUT -p icmp -j ACCEPT
-A INPUT -i lo -j ACCEPT
-A INPUT -p tcp -m state --state NEW -m tcp --dport 22 -j ACCEPT
-A INPUT -j REJECT --reject-with icmp-host-prohibited
"""


def test_iptables_rules_are_read_in_order():
    from mas.health import iptables_allows
    assert iptables_allows("-P INPUT ACCEPT\n-A INPUT -p tcp --dport 22 -j ACCEPT\n") is None  # lets all in
    assert iptables_allows("-P INPUT ACCEPT\n-A INPUT -m conntrack --ctstate INVALID -j DROP\n") is None
    allows = iptables_allows(IPTABLES_RHEL)  # the RHEL / CentOS default: a final REJECT
    assert allows(22, "tcp") and not allows(80, "tcp") and not allows(22, "udp")
    allows = iptables_allows(IPTABLES_RHEL.replace(
        "-A INPUT -j REJECT", "-A INPUT -p tcp -m multiport --dports 80,443 -j ACCEPT\n"
        "-A INPUT -p udp -m udp --dport 19000:19200 -j ACCEPT\n-A INPUT -j REJECT"))
    assert allows(80, "tcp") and allows(443, "tcp") and allows(19132, "udp") and not allows(19132, "tcp")
    # a DROP policy, rules in a chain of their own, and rules for some addresses only (not counted)
    allows = iptables_allows("-P INPUT DROP\n-N web\n-A INPUT -s 10.0.0.0/8 -j ACCEPT\n-A INPUT -j web\n"
                             "-A web -p tcp --dport 443 -j ACCEPT\n-A web -p tcp ! --dport 80 -j ACCEPT\n")
    assert allows(443, "tcp") and not allows(80, "tcp") and not allows(8080, "tcp")
    # a REJECT placed after the ACCEPT does not undo it; one placed before wins
    allows = iptables_allows("-P INPUT ACCEPT\n-A INPUT -p tcp --dport 80 -j DROP\n-A INPUT -p tcp --dport 80 -j ACCEPT\n")
    assert not allows(80, "tcp") and allows(443, "tcp")


def test_an_iptables_firewall_that_blocks_the_web_ports_is_reported_and_opened(env):
    client, host, db, h = env
    host.write_text("/usr/sbin/iptables", "")
    host.write_text("/usr/sbin/ip6tables", "")
    host.write_text("/usr/sbin/netfilter-persistent", "")
    host._commands = {"iptables -S": {"output": IPTABLES_RHEL},
                      "iptables -C *": {"output": "Bad rule", "returncode": 1},
                      "ip6tables -C *": {"output": "Bad rule", "returncode": 1},
                      "iptables -I *": {"output": ""}, "ip6tables -I *": {"output": ""},
                      "systemd-run *": {"output": "run-parts: executing /usr/share/netfilter-persistent/plugins.d"},
                      **host._commands}
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    fw = next(c for c in checks if c["title"].startswith("The firewall blocks"))
    assert fw["title"] == "The firewall blocks the web ports 80 and 443" and fw["target"] == "iptables"
    r = fix(client, h, "firewall-open-web", "iptables")
    assert r.status_code == 200 and r.json()["ok"], r.json()
    for tool in ("iptables", "ip6tables"):
        for port in ("80", "443"):
            assert [tool, "-I", "INPUT", "-p", "tcp", "--dport", port, "-j", "ACCEPT"] in host.executed
    assert ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "netfilter-persistent", "save"] in host.executed
    assert "netfilter-persistent" in r.json()["output"]
    # once the rules are there, nothing is reported and the fix is refused
    host._commands["iptables -S"] = {"output": IPTABLES_RHEL.replace(
        "-P OUTPUT ACCEPT\n", "-P OUTPUT ACCEPT\n-A INPUT -p tcp -m tcp --dport 443 -j ACCEPT\n"
        "-A INPUT -p tcp -m tcp --dport 80 -j ACCEPT\n")}
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    assert not any(c["title"].startswith("The firewall blocks") for c in checks)
    assert fix(client, h, "firewall-open-web", "iptables").status_code != 200


def test_iptables_rules_are_saved_where_the_system_reloads_them(tmp_path):
    from mas.healthfix import HealthFixer
    host = FixtureHost(tmp_path / "root")
    host.write_text("/usr/sbin/iptables", "")
    host._commands = {"iptables -C *": {"output": "", "returncode": 0}, "systemd-run *": {"output": ""}}
    fixer = HealthFixer(host, Config(), tmp_path / "backups", None, None)
    # RHEL with iptables-services: the rules file, replaced whole
    host.write_text("/etc/sysconfig/iptables", "*filter\n")
    r = fixer._iptables_open([(443, "udp")])
    assert r["ok"] and "/etc/sysconfig/iptables" in r["output"]
    assert not any(a[:2] == ["iptables", "-I"] for a in host.executed)  # the rule was already there
    script = next(a for a in host.executed if a[0] == "systemd-run")[-1]
    assert script == "iptables-save > /etc/sysconfig/iptables.mas-new && mv /etc/sysconfig/iptables.mas-new /etc/sysconfig/iptables"
    # nowhere Mas knows: open now, and said plainly that a reboot drops it
    host.remove("/etc/sysconfig/iptables")
    r = fixer._iptables_open([(443, "udp")])
    assert r["ok"] and "next reboot" in r["output"]


NFT = Path(__file__).parent / "fixtures" / "nft"  # `nft -j list ruleset` of real rulesets (nft 1.0.9)


def test_nftables_rulesets_are_read():
    from mas.health import nft_allows
    assert nft_allows(json.loads((NFT / "debian-default.json").read_text())) is None  # lets all in
    # policy drop, sets, a range, a jump, ct state, lo and a private network (not counted)
    allows = nft_allows(json.loads((NFT / "drop-policy.json").read_text()))
    assert allows(22, "tcp") and allows(80, "tcp") and allows(443, "tcp") and allows(19132, "udp")
    assert allows(25565, "udp") and not allows(443, "udp") and not allows(8080, "tcp") and not allows(5432, "tcp")
    # what iptables-nft wrote holds matches nft's JSON cannot show: never reported from it (iptables -S reads it)
    iptables_nft = json.loads((NFT / "iptables-nft.json").read_text())
    assert nft_allows(iptables_nft, skip_iptables=True) is None
    assert nft_allows(iptables_nft)(8080, "tcp")  # not understood: "allowed", nothing said


def test_an_nftables_firewall_is_reported_with_what_to_add(env):
    client, host, db, h = env
    host.write_text("/usr/sbin/nft", "")
    host.write_text("/etc/nftables.conf", "")
    ruleset = json.loads((NFT / "drop-policy.json").read_text())
    for item in ruleset["nftables"]:  # the web ports out of the set
        if "set" in item:
            item["set"]["elem"] = [8443]
    host._commands = {"nft -j list ruleset": {"output": json.dumps(ruleset)}, **host._commands}
    checks = client.get("/api/health/checks", params={"refresh": 1}).json()["checks"]
    fw = next(c for c in checks if c["title"].startswith("The firewall blocks"))
    assert fw["title"] == "The firewall blocks the web ports 80 and 443" and fw["target"] == "nftables"
    assert "tcp dport { 80, 443 } accept" in fw["fix"] and fw["action"] is None  # the person's own file
    assert fix(client, h, "firewall-open-web", "nftables").status_code != 200


def test_an_arch_server_not_upgraded_for_a_month(tmp_path):
    from mas.health import check_arch_upgrade, check_updates, last_full_upgrade
    host = FixtureHost(tmp_path / "root")
    host.write_text("/etc/os-release", "NAME=\"Arch Linux\"\nID=arch\n")
    assert check_arch_upgrade(host) == []  # no log: nothing known
    log = ("[2026-10-01T09:00:00+0000] [PACMAN] Running 'pacman -S --noconfirm base'\n"
           "[2026-10-01T09:00:05+0000] [ALPM] installed base (3-3)\n")
    host.write_text("/var/log/pacman.log", log)
    assert last_full_upgrade(host).isoformat().startswith("2026-10-01T09:00")  # installed, never upgraded since
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    [c] = check_arch_upgrade(host, now)
    assert c.title == "The server has not been upgraded for 78 days" and "pacman -Syu" in c.fix and c.action is None
    # a full upgrade since: the latest one counts, not a single package installed later
    host.write_text("/var/log/pacman.log", log + "[2026-12-10T08:30:00+0000] [PACMAN] starting full system upgrade\n"
                    "[2026-12-18T08:30:00+0000] [PACMAN] Running 'pacman -S htop'\n")
    assert check_arch_upgrade(host, now) == []
    assert last_full_upgrade(host).day == 10
    assert not [c for c in check_updates(host) if "unattended" in c.detail]  # never "install automatic updates"


def test_a_gentoo_server_whose_world_was_not_updated_for_a_month(tmp_path):
    from mas.health import check_gentoo_upgrade, check_updates, last_world_update
    host = FixtureHost(tmp_path / "root")
    host.write_text("/etc/os-release", "NAME=Gentoo\nID=gentoo\n")
    assert check_gentoo_upgrade(host) == []  # no log: nothing known
    t0 = int(datetime(2026, 10, 1, 9, tzinfo=timezone.utc).timestamp())
    log = (f"{t0}:  *** emerge --noreplace --getbinpkg dev-vcs/git www-servers/nginx\n"
           f"{t0 + 60}:  *** exiting successfully.\n")
    host.write_text("/var/log/emerge.log", log)
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    [c] = check_gentoo_upgrade(host, now)
    assert c.title == "The server has not been upgraded for 78 days" and "@world" in c.fix and c.action is None
    t1 = int(datetime(2026, 12, 10, 8, tzinfo=timezone.utc).timestamp())
    # a pretend run and a failed one do not count; a finished -uDN @world does
    host.write_text("/var/log/emerge.log", log + f"{t1}:  *** emerge -puDN @world\n{t1}:  *** exiting successfully.\n"
                    f"{t1}:  *** emerge --update --deep @world\n{t1 + 9}:  *** exiting unsuccessfully with status '1'.\n")
    assert last_world_update(host).day == 1
    host.write_text("/var/log/emerge.log", log + f"{t1}:  *** emerge -avuDN @world\n{t1 + 900}:  *** exiting successfully.\n")
    assert last_world_update(host).day == 10 and check_gentoo_upgrade(host, now) == []
    assert not [c for c in check_updates(host) if "unattended" in c.detail]


def test_a_void_server_whose_packages_were_not_upgraded_for_a_month(tmp_path):
    """Void keeps no log of upgrades: the last day many packages changed at once is the last `xbps-install -Su`."""
    from mas.health import check_updates, check_void_upgrade, last_xbps_upgrade
    host = FixtureHost(tmp_path / "root")
    host.write_text("/etc/os-release", 'NAME="Void"\nID="void"\n')
    assert check_void_upgrade(host) == []  # no package database: nothing known

    def pkgdb(days):
        entries = "".join(f"<key>p{i}</key><dict><key>install-date</key>\n\t<string>{d} 09:44 UTC</string></dict>"
                          for i, d in enumerate(days))
        host.write_text("/var/db/xbps/pkgdb-0.38.plist", f'<?xml version="1.0"?><plist><dict>{entries}</dict></plist>')

    pkgdb(["2026-10-01"] * 40 + ["2026-12-15"] * 3)  # installed in October, three packages added since
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    [c] = check_void_upgrade(host, now)
    assert c.title == "The server has not been upgraded for 79 days" and "xbps-install -Su" in c.fix
    assert [x.title for x in check_updates(host) if "upgraded" in x.title]  # its family's check, not unattended-*
    pkgdb(["2026-10-01"] * 40 + ["2026-12-15"] * 12)  # an upgrade
    assert last_xbps_upgrade(host).day == 15 and check_void_upgrade(host, now) == []
    pkgdb(["2026-12-01"] * 4)  # a tiny system: its installation counts
    assert last_xbps_upgrade(host).day == 1


def test_automatic_updates_on_devuan_need_cron(env):
    """sysvinit: no apt-daily timer; cron runs /etc/cron.daily/apt-compat, so unattended-upgrades alone is not enough."""
    from mas.health import auto_updates, check_updates
    client, host, db, h = env
    host.real("/run/systemd/system").rmdir()
    host._init = None
    host.write_text("/etc/os-release", 'ID=devuan\nID_LIKE=debian\nVERSION_ID="5"\n')
    host.write_text("/proc/1/comm", "init\n")
    host.makedirs("/etc/init.d")
    host.write_text("/usr/sbin/service", "")
    host.write_text("/usr/bin/unattended-upgrade", "")
    host._commands = {"apt-config dump *": {"output": 'APT::Periodic::Unattended-Upgrade "1";\n'}, **host._commands}
    assert auto_updates(host, "debian") is False  # configured, but nothing runs it
    [c] = [c for c in check_updates(host) if c.action == "updates-auto"]
    assert "cron" in c.fix and c.target == "debian"
    host.write_text("/etc/cron.daily/apt-compat", "#!/bin/sh\n")
    host.write_text("/usr/sbin/cron", "")
    assert auto_updates(host, "debian") is True
    assert not [c for c in check_updates(host) if c.action == "updates-auto"]
    from mas.healthfix import AUTO_UPDATES_SCRIPTS
    assert "apt-get install -y -qq cron" in AUTO_UPDATES_SCRIPTS["debian"]  # the fix makes cron run it


def test_links_to_other_users_files_are_reported_and_protected(tmp_path):
    """fs.protected_hardlinks off (no systemd to turn it on: Alpine, Devuan): reported, and the fix turns both on."""
    from mas.health import check_link_protection
    import subprocess

    from mas.healthfix import PROTECT_LINKS_SCRIPT, FixError, HealthFixer
    host = FixtureHost(server.build(tmp_path / "srv"))
    assert check_link_protection(host) == []  # not readable: nothing said
    host.write_text("/proc/sys/fs/protected_hardlinks", "0\n")
    host.write_text("/proc/sys/fs/protected_symlinks", "1\n")
    [c] = check_link_protection(host)
    assert c.level == "warning" and c.action == "protect-links" and "fs.protected_hardlinks is off" in c.detail
    host._commands = {**host._commands, "*": {"returncode": 0}}
    fixer = HealthFixer(host, Config(), tmp_path / "backups")
    assert fixer.apply("protect-links", "links")["ok"]
    assert ["sh", "-c", PROTECT_LINKS_SCRIPT] in [host._argv(a)[-3:] for a in host.executed]
    assert subprocess.run(["sh", "-n", "-c", PROTECT_LINKS_SCRIPT]).returncode == 0
    host.write_text("/proc/sys/fs/protected_hardlinks", "1\n")
    with pytest.raises(FixError):  # fixed: nothing to do anymore
        fixer.apply("protect-links", "links")


def test_logs_are_never_read_through_a_hard_link(tmp_path):
    """A user who may link /etc/shadow into the log folder of their service gets nothing shown."""
    import os

    from mas.host import Host
    host = Host(tmp_path)
    (tmp_path / "secret").write_text("root:$6$hash\n")
    (tmp_path / "log").mkdir()
    os.link(tmp_path / "secret", tmp_path / "log" / "error.log")
    assert host.tail("/log/error.log", 10) is None
    (tmp_path / "log" / "app.log").write_text("ok\n")
    assert host.tail("/log/app.log", 10) == ["ok"]


def test_growing_logs_are_never_read_through_a_link_or_a_fifo(tmp_path):
    """nginx's logs read as they grow (site statistics, cluster traffic): a link or a FIFO planted in a log folder
    its owner may write (Alpine's /var/log/nginx belongs to nginx) gives nothing and never blocks."""
    import os

    from mas.host import Host
    host = Host(tmp_path)
    (tmp_path / "secret").write_text("root:$6$hash\n")
    (tmp_path / "logs").mkdir()
    os.symlink(tmp_path / "secret", tmp_path / "logs" / "sym.log")
    os.link(tmp_path / "secret", tmp_path / "logs" / "hard.log")
    os.mkfifo(tmp_path / "logs" / "fifo.log")
    for name in ("sym.log", "hard.log", "fifo.log"):
        assert host.read_tail(f"/logs/{name}", 1000) == b"" and host.read_from(f"/logs/{name}", 0, 1000) == b""
    (tmp_path / "logs" / "access.log").write_bytes(b"a\nb\nc\n")
    assert host.read_from("/logs/access.log", 2, 100) == b"b\nc\n" and host.read_tail("/logs/access.log", 4) == b"c\n"


def test_mas_rotates_the_logs_of_nginx_where_logrotate_does_not(env, tmp_path):
    import gzip
    import os
    from mas import logrotation
    client, host, db, h = env
    host.makedirs("/var/log/nginx")
    host.remove("/usr/sbin/logrotate")
    folder = host.real("/var/log/nginx")
    (folder / "mas-app-shop.access.log").write_text("today\n")
    (folder / "mas-app-shop.access.log.1").write_text("yesterday\n")
    for n in range(2, 15):
        (folder / f"mas-app-shop.access.log.{n}.gz").write_bytes(gzip.compress(f"day {n}\n".encode()))
    (folder / "error.log").write_text("")  # empty: stays (notifempty)
    secret = tmp_path / "secret"
    secret.write_text("root only\n")
    (folder / "evil.log").symlink_to(secret)  # a link planted by nginx's user: never read nor moved
    (folder / "trap.log.1").symlink_to(secret)
    (folder / "trap.log").write_text("x\n")
    host._commands["nginx -s reopen"] = {"returncode": 0}

    assert logrotation.tick(db, host, now=1_000_000) == ["mas-app-shop.access.log", "trap.log"]
    assert ["nginx", "-s", "reopen"] in host.executed
    assert not (folder / "mas-app-shop.access.log").exists()
    assert (folder / "mas-app-shop.access.log.1").read_text() == "today\n"
    assert gzip.decompress((folder / "mas-app-shop.access.log.2.gz").read_bytes()) == b"yesterday\n"
    assert gzip.decompress((folder / "mas-app-shop.access.log.14.gz").read_bytes()) == b"day 13\n"  # day 14 dropped
    assert not (folder / "mas-app-shop.access.log.15.gz").exists()
    assert (folder / "error.log").exists() and os.path.islink(folder / "evil.log")
    # the link was moved as a link, its target never copied nor removed
    assert os.path.islink(folder / "trap.log.2") and secret.read_text() == "root only\n"
    assert not (folder / "trap.log.2.gz").exists()
    # sitestats reads the new layout, oldest first
    from mas.config import Config
    from mas.sitestats import access_logs
    logs = access_logs(host, Config(), {"id": "shop", "mode": "managed"})
    assert logs[0].endswith(".14.gz") and logs[-1].endswith(".access.log.1")

    host.executed.clear()  # once a day
    assert logrotation.tick(db, host, now=1_000_000 + 3600) is None and not host.executed

    # without systemd: Mas's log and the apps' logs, held open by their processes, copied then emptied past 20 MB
    host.makedirs("/var/log/mas")
    big = host.real("/var/log/mas/mas-app-shop.log")
    big.write_bytes(b"x" * 64)
    host.real("/var/log/mas/mas-app-small.log").write_bytes(b"y")
    with open(big, "ab") as held:  # the app's open file
        assert logrotation.rotate_mas_logs(host, max_bytes=10) == ["/var/log/mas/mas-app-shop.log"]
        held.write(b"after\n")
    assert host.real("/var/log/mas/mas-app-shop.log.1").read_bytes() == b"x" * 64
    assert big.read_bytes().lstrip(b"\0") == b"after\n"
    assert not host.real("/var/log/mas/mas-app-small.log.1").exists()
    assert logrotation.rotate_mas_logs(host, max_bytes=1) == ["/var/log/mas/mas-app-shop.log",
                                                               "/var/log/mas/mas-app-small.log"]
    assert host.real("/var/log/mas/mas-app-shop.log.2.gz").exists()
    # logrotate with a rule for nginx: left to it
    host.write_text("/usr/sbin/logrotate", "")
    host.write_text("/etc/logrotate.d/nginx", "/var/log/nginx/*.log {\n daily\n}\n")
    host.write_text("/etc/logrotate.d/mas", "/var/log/mas.log /var/log/mas/*.log {\n weekly\n}\n")
    host.executed.clear()
    assert logrotation.tick(db, host, now=1_000_000 + 2 * logrotation.EVERY) is None and not host.executed
