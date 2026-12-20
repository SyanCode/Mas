"""Other systems than Debian + systemd + nginx + Docker: OpenRC, Podman, no `ss`, HAProxy and Traefik."""

from __future__ import annotations

import json

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth
from mas.actions import _command, available_actions
from mas.api import create_app
from mas.collectors import ScanContext
from mas.collectors import openrc, ports, proxies
from mas.config import Config
from mas.correlator import scan
from mas.db import Database
from mas.health import check_platform
from mas.host import FixtureHost, Host
from mas.models import Manager, Service
from mas.platform import detect, docker_socket, family_of, parse_os_release, translate_argv


def which_only(*present):
    return lambda name: f"/usr/bin/{name}" if name in present else None


# -- command translation -----------------------------------------------------------------------------------------


def test_systemctl_becomes_rc_service_on_openrc():
    w = which_only()
    assert translate_argv(["systemctl", "reload", "nginx"], "openrc", w) == ["rc-service", "nginx", "reload"]
    assert translate_argv(["systemctl", "restart", "php-fpm83.service"], "openrc", w) == ["rc-service", "php-fpm83", "restart"]
    assert translate_argv(["systemctl", "enable", "redis"], "openrc", w) == ["rc-update", "add", "redis", "default"]
    assert translate_argv(["systemctl", "disable", "redis"], "openrc", w) == ["rc-update", "del", "redis", "default"]
    assert translate_argv(["systemctl", "is-active", "--quiet", "mas"], "openrc", w) == ["rc-service", "-q", "mas", "status"]
    assert translate_argv(["systemctl", "daemon-reload"], "openrc", w) == ["true"]


def test_systemctl_untouched_on_systemd_and_odd_commands_untouched():
    w = which_only("docker")
    argv = ["systemctl", "reload", "nginx"]
    assert translate_argv(argv, "systemd", w) == argv
    # unknown verbs and names starting with a dash are left as they are (several units: see below)
    for odd in (["systemctl", "show", "x"], ["systemctl", "list-units"]):
        assert translate_argv(odd, "openrc", w) == odd


def test_docker_becomes_podman_only_when_docker_is_missing():
    assert translate_argv(["docker", "compose", "up", "-d"], "systemd", which_only("podman")) == \
        ["podman", "compose", "up", "-d"]
    assert translate_argv(["docker", "ps"], "systemd", which_only("docker", "podman")) == ["docker", "ps"]
    assert translate_argv(["docker", "ps"], "systemd", which_only()) == ["docker", "ps"]


def test_real_host_translates_before_running(tmp_path, monkeypatch):
    (tmp_path / "sbin").mkdir()
    (tmp_path / "sbin" / "openrc-run").write_text("")
    host = Host(tmp_path)
    assert host.init_system == "openrc"
    seen = []
    monkeypatch.setattr("subprocess.run", lambda argv, **kw: seen.append(argv) or
                        type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    host.run(["systemctl", "reload", "nginx"])
    assert seen == [["rc-service", "nginx", "reload"]]


# -- platform detection ------------------------------------------------------------------------------------------


def test_os_release_families():
    alpine = parse_os_release('NAME="Alpine Linux"\nID=alpine\nVERSION_ID=3.20.1\n')
    assert alpine["ID"] == "alpine" and family_of(alpine) == "alpine"
    assert family_of(parse_os_release("ID=rocky\nID_LIKE=\"rhel centos fedora\"")) == "rhel"
    assert family_of(parse_os_release("ID=linuxmint\nID_LIKE=ubuntu")) == "debian"
    assert family_of(parse_os_release("ID=nixos")) == "other"
    chimera = parse_os_release("NAME=\"Chimera\"\nID=\"chimera\"\nPRETTY_NAME=\"Chimera Linux\"")
    assert family_of(chimera) == "chimera"  # dinit, apk 3


def _alpine(tmp_path, podman=True):
    root = tmp_path / "root"
    for rel, text in {
        "etc/os-release": 'PRETTY_NAME="Alpine Linux v3.20"\nID=alpine\nVERSION_ID=3.20.1\n',
        "run/openrc/softlevel": "default", "sbin/openrc-run": "", "usr/sbin/nginx": "",
        "etc/nginx/nginx.conf": "", "etc/haproxy/haproxy.cfg": "", "sys/fs/cgroup/cgroup.controllers": "memory",
    }.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    if podman:
        (root / "run/podman").mkdir(parents=True)
        (root / "run/podman/podman.sock").write_text("")
        (root / "usr/bin").mkdir(parents=True, exist_ok=True)
        (root / "usr/bin/podman").write_text("")
    (tmp_path / "commands.json").write_text(json.dumps({"uname -m": {"output": "aarch64\n"}}))
    return FixtureHost(tmp_path)


def test_detect_alpine_with_podman(tmp_path):
    info = detect(_alpine(tmp_path)).as_dict()
    assert (info["family"], info["init"], info["package_manager"], info["arch"]) == ("alpine", "openrc", "apk", "aarch64")
    assert info["container_engine"] == "podman" and info["container_socket"] == "/run/podman/podman.sock"
    assert {"nginx", "haproxy"} <= set(info["web_servers"])
    feats = {f["key"]: f for f in info["features"]}
    assert feats["init"]["ok"] and feats["deploy"]["ok"] and "supervise-daemon" in feats["deploy"]["detail"]
    assert feats["containers"]["ok"]
    assert info["supported"] is True


def test_podman_socket_is_used_for_the_docker_api(tmp_path):
    host = _alpine(tmp_path)
    assert docker_socket(host) == "/run/podman/podman.sock" and host.has_docker()
    assert not _alpine(tmp_path / "b", podman=False).has_docker()


def test_health_says_openrc_apps_have_no_sandbox(tmp_path):
    titles = [c.title for c in check_platform(_alpine(tmp_path))]
    assert any("OpenRC" in t for t in titles)


# -- OpenRC services -------------------------------------------------------------------------------------------

RC_STATUS = """ nginx                                      [  started  ]
 sshd                                       [  started  ]
 shop-api                                   [  started  ]
 worker                                     [  crashed  ]
 old                                        [  stopped  ]
"""

INIT_SCRIPT = """#!/sbin/openrc-run
description="Shop API"
command="/usr/bin/node"
command_args="server.js"
command_user="shop:shop"
directory="/srv/shop"
pidfile="/run/shop-api.pid"
output_log="/var/log/shop-api.log"
"""


def test_openrc_collector_keeps_started_user_services(tmp_path):
    host = _alpine(tmp_path)
    (tmp_path / "commands.json").write_text(json.dumps({"rc-status --servicelist --nocolor": {"output": RC_STATUS}}))
    host = FixtureHost(tmp_path)
    host.write_text("/etc/init.d/shop-api", INIT_SCRIPT)
    host.write_text("/run/shop-api.pid", "4242\n")
    found = {s.name: s for s in openrc.collect(ScanContext(host))}
    assert set(found) == {"shop-api", "worker"}  # nginx and sshd belong to the OS, "old" is stopped
    api = found["shop-api"]
    assert (api.main_pid, api.user, api.working_directory, api.exec_start) == (4242, "shop", "/srv/shop", "/usr/bin/node server.js")
    assert api.log_paths == ["/var/log/shop-api.log"]


def test_openrc_collector_does_nothing_on_systemd(host):
    assert openrc.collect(ScanContext(host)) == []


def test_openrc_actions_are_rc_commands():
    svc = Service(id="shop-api", name="shop-api", manager=Manager.OPENRC, unit="shop-api")
    assert "enable" in available_actions(svc)
    assert _command(None, svc, "restart") == ["rc-service", "shop-api", "restart"]
    assert _command(None, svc, "enable") == ["rc-update", "add", "shop-api", "default"]
    bad = Service(id="x", name="x", manager=Manager.OPENRC, unit="-x;reboot")
    try:
        _command(None, bad, "start")
    except Exception as exc:
        assert "invalid" in str(exc)
    else:
        raise AssertionError("an invalid name must be refused")


# -- listening sockets without ss ------------------------------------------------------------------------------

PROC_TCP = """  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 0100007F:0BB8 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 5001 1
   1: 00000000:0050 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 5002 1
   2: 0100007F:1F90 0100007F:C350 01 00000000:00000000 00:00000000 00000000     0        0 5003 1
"""
PROC_TCP6 = """  sl  local_address                         remote_address                        st tx_queue rx_queue
   0: 00000000000000000000000001000000:1F41 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 5004 1
"""
PROC_UNIX = """Num       RefCount Protocol Flags    Type St Inode Path
0000000000000000: 00000002 00000000 00010000 0001 01 6001 /run/php-fpm83/www.sock
0000000000000000: 00000002 00000000 00000000 0001 03 6002 /run/connected.sock
"""


def test_proc_net_parsers():
    assert ports.parse_proc_net_tcp(PROC_TCP) == [("127.0.0.1", 3000, 5001), ("0.0.0.0", 80, 5002)]
    assert ports.parse_proc_net_tcp(PROC_TCP6) == [("::1", 8001, 5004)]
    assert ports.parse_proc_net_unix(PROC_UNIX) == [("/run/php-fpm83/www.sock", 6001)]


def test_ports_fall_back_to_proc_when_ss_is_missing(tmp_path):
    host = _alpine(tmp_path)
    host.write_text("/proc/net/tcp", PROC_TCP)
    host.write_text("/proc/net/tcp6", PROC_TCP6)
    host.write_text("/proc/net/unix", PROC_UNIX)
    host.write_text("/proc/310/comm", "node\n")
    host.write_text("/proc/310/fd/7", "socket:[5001]")  # FixtureHost: a file holding the link target
    host.write_text("/proc/1/comm", "init\n")
    host.write_text("/proc/1/fd/3", "socket:[5002]")
    found = {s.port: s for s in ports.collect(ScanContext(host))}
    assert set(found) == {3000, 80, 8001}
    assert (found[3000].process, found[3000].pid, found[3000].is_loopback) == ("node", 310, True)
    assert found[80].pid == 1
    unix = ports.collect_unix(ScanContext(host))
    assert [u.address for u in unix] == ["/run/php-fpm83/www.sock"]


# -- HAProxy and Traefik -----------------------------------------------------------------------------------------

HAPROXY = """
global
    daemon
frontend web
    bind *:80
    bind *:443 ssl crt /etc/haproxy/certs/site.pem
    acl is_shop hdr(host) -i shop.example.com www.shop.example.com
    acl is_api  hdr_dom(host) -i api.example.com
    acl is_admin path_beg /admin
    use_backend shop if is_shop
    use_backend api if is_api
    use_backend admin if is_admin
    use_backend blog if { req.hdr(host) -i blog.example.com }
    default_backend fallback
backend shop
    server s1 127.0.0.1:3000 check
backend api
    server a1 127.0.0.1:4000
backend admin
    server x 127.0.0.1:9999
backend blog
    server b 10.0.0.5:8080
backend fallback
    server f 127.0.0.1:8081
"""


def test_haproxy_routes_become_sites():
    sites = proxies.parse_haproxy([("/etc/haproxy/haproxy.cfg", HAPROXY)])
    by = {tuple(s.names): s for s in sites}
    assert ("shop.example.com", "www.shop.example.com") in by and ("api.example.com",) in by
    assert ("blog.example.com",) in by and () in by  # the default backend, without a name
    shop = by[("shop.example.com", "www.shop.example.com")]
    assert shop.server == "haproxy" and shop.ssl and shop.ports == [80, 443]
    assert (shop.proxy[0].target.host, shop.proxy[0].target.port) == ("127.0.0.1", 3000)
    assert not any(s.proxy[0].target.port == 9999 for s in sites)  # a path condition is not a site


TRAEFIK = """
http:
  routers:
    app:
      rule: "Host(`app.example.com`) || Host(`www.app.example.com`)"
      service: app
      tls: {}
    broken:
      rule: "PathPrefix(`/x`)"
      service: app
  services:
    app:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:5000"
"""


def test_traefik_file_provider_and_labels():
    sites = proxies.parse_traefik([("/etc/traefik/dynamic/app.yml", TRAEFIK)])
    assert len(sites) == 1 and sites[0].names == ["app.example.com", "www.app.example.com"]
    assert sites[0].ssl and sites[0].proxy[0].target.port == 5000
    labels = {"traefik.enable": "true", "traefik.http.routers.w.rule": "Host(`wiki.example.com`)",
              "traefik.http.routers.x.rule": "Host(`evil;rm -rf`)"}
    assert proxies.label_domains(labels) == ["wiki.example.com"]
    assert proxies.label_domains({"caddy": "https://cloud.example.com"}) == ["cloud.example.com"]
    assert proxies.label_domains({"traefik.enable": "false", "traefik.http.routers.w.rule": "Host(`a.b.c`)"}) == []
    assert proxies.parse_traefik([("/etc/traefik/x.yml", "{{{ not yaml")]) == []


def test_scan_reads_haproxy_sites(tmp_path):
    srv = server.build(tmp_path / "srv")
    host = FixtureHost(srv)
    host.write_text("/etc/haproxy/haproxy.cfg", HAPROXY)
    services = scan(host).services
    names = {d for s in services for d in s.domains}
    assert {"api.example.com", "blog.example.com"} <= names


# -- API ---------------------------------------------------------------------------------------------------------


def test_platform_endpoint_needs_a_session(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password("correct horse battery"))
    client = TestClient(create_app(host, Config(cookie_secure=False), db, background=False))
    assert client.get("/api/platform").status_code == 401
    client.post("/api/login", json={"username": "admin", "password": "correct horse battery"})
    info = client.get("/api/platform").json()
    assert {"init", "family", "features", "container_engine"} <= set(info)


def test_installer_knows_openrc_and_alpine():
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    script = (root / "deploy" / "install.sh").read_text()
    assert "INIT=openrc" in script and "alpine) FAMILY=alpine" in script and "apk add" in script
    assert subprocess.run(["bash", "-n", str(root / "deploy" / "install.sh")]).returncode == 0
    openrc_script = (root / "deploy" / "mas.openrc").read_text()
    assert openrc_script.startswith("#!/sbin/openrc-run") and 'command_args="serve"' in openrc_script
    # Devuan: sysvinit found from PID 1 and the tools its script needs; Mas's own script for it
    assert "INIT=sysvinit" in script and '"$SRC/deploy/mas.sysv" /etc/init.d/mas' in script
    sysv = root / "deploy" / "mas.sysv"
    assert subprocess.run(["sh", "-n", str(sysv)]).returncode == 0
    assert "# Provides:          mas\n" in sysv.read_text() and "/opt/mas/venv/bin/mas serve" in sysv.read_text()


def test_systemd_run_runs_the_command_itself_on_openrc():
    w = which_only("rc-service")
    assert translate_argv(["systemd-run", "--quiet", "--wait", "--collect", "--pipe", "bash", "-c", "x"], "openrc", w) \
        == ["bash", "-c", "x"]
    assert translate_argv(["systemd-run", "--quiet", "--wait", "--unit", "mas-certbot-1", "--setenv=A=1", "certbot", "renew"],
                          "openrc", w) == ["env", "A=1", "certbot", "renew"]
    detached = ["systemd-run", "--unit=u", "--no-block", "mas", "self-update"]
    assert translate_argv(detached, "openrc", w) == detached  # started in the background by its caller
    assert translate_argv(["systemd-run", "--wait", "x"], "systemd", w) == ["systemd-run", "--wait", "x"]
    # sysvinit (Devuan), runit, a container: no systemd to ask, the command runs itself
    assert translate_argv(["systemd-run", "--quiet", "--wait", "--pipe", "sh", "-c", "x"], "unknown", w) == ["sh", "-c", "x"]


def test_dashboard_update_runs_detached_on_openrc(tmp_path, monkeypatch):
    from mas import webupdate
    host = _alpine(tmp_path)
    db = Database(tmp_path / "mas.db")
    cfg = Config(db_path=str(tmp_path / "mas.db"), venv_dir=str(tmp_path / "venv"), src_dir=str(tmp_path / "src"))
    started = []

    class Proc:
        pid = 4242

    monkeypatch.setattr(webupdate.subprocess, "Popen", lambda argv, **kw: started.append((argv, kw)) or Proc())
    up = webupdate.Updater(host, cfg, db)
    assert up.start("admin") == {"started": True}
    argv, kw = started[0]
    assert argv[-1] == "self-update" and kw["start_new_session"] and kw["env"]["MAS_NO_UPDATE_CHECK"] == "1"
    assert up._unit_state() == "inactive"  # no /proc/4242 in the fixture: finished
    (tmp_path / "root/proc/4242").mkdir(parents=True)
    (tmp_path / "root/proc/4242/cmdline").write_text("/opt/mas/venv/bin/mas\0self-update\0")
    assert up._unit_state() == "active"
    assert not any(a[0] == "systemd-run" for a in host.executed)


def test_restart_hint_names_the_init_system(monkeypatch):
    from mas import cli
    from mas.host import Host
    monkeypatch.setattr(Host, "init_system", property(lambda self: "openrc"))
    assert cli.restart_hint() == "sudo rc-service mas restart"
    monkeypatch.setattr(Host, "init_system", property(lambda self: "systemd"))
    assert cli.restart_hint() == "sudo systemctl restart mas"


def test_installer_handles_old_node_old_python_and_ubuntus_ipv6_message():
    import re
    import subprocess
    from pathlib import Path
    script = (Path(__file__).resolve().parent.parent / "deploy" / "install.sh").read_text()
    # Rocky/RHEL 9 ship Node 16, Ubuntu 22.04 Node 12 and Python 3.10
    assert "module enable \"nodejs:$stream\"" in script and "sha256sum -c" in script
    assert "python3.11 python3.11-venv" in script
    # the IPv6 test of nginx -t, run as bash with each spelling of errno 97
    cond = re.search(r'\nif (\[ ! -e /proc/net/if_inet6 \].*?\]\]); then', script, re.S).group(1)
    cond = cond.replace("[ ! -e /proc/net/if_inet6 ] && ", "")
    for message, expected in (("socket() [::]:80 failed (97: Address family not supported by protocol)", 0),
                              ("nginx: [emerg] socket() [::]:80 failed (97: Unknown error)", 0),
                              ("nginx: [emerg] bind() to 0.0.0.0:80 failed (98: Address in use)", 1)):
        run = subprocess.run(["bash", "-c", f"NGINX_TEST=\"$1\"; {cond}", "x", message])
        assert run.returncode == expected, message


def test_health_asks_to_redeploy_apps_whose_openrc_variables_are_in_the_old_format(tmp_path):
    from mas.health import check_platform
    host = _alpine(tmp_path)
    host.makedirs("/etc/mas/apps")
    host.write_text("/etc/mas/apps/shop.env.sh", "API='1'\n")  # written before the _masenv_ prefix
    host.write_text("/etc/mas/apps/blog.env.sh", "_masenv_API='1'\n")
    host.write_text("/etc/mas/apps/empty.env.sh", "")
    (c,) = [c for c in check_platform(host) if c.category == "security"]
    assert c.level == "error" and c.detail.startswith("shop:")


def test_code_parses_on_the_oldest_supported_python():
    """The installer accepts Python 3.11 (Debian 12): no syntax of later versions (PEP 701 f-strings...)."""
    import shutil
    import subprocess
    from pathlib import Path

    py = shutil.which("python3.11")
    if py is None:
        pytest.skip("python3.11 not installed")
    root = Path(__file__).resolve().parent.parent / "mas"
    script = ("import ast, pathlib, sys\n"
              "bad = []\n"
              "for p in pathlib.Path(sys.argv[1]).rglob('*.py'):\n"
              "    try:\n        ast.parse(p.read_text(), str(p))\n"
              "    except SyntaxError as e:\n        bad.append(f'{p}:{e.lineno}: {e.msg}')\n"
              "print('\\n'.join(bad)); sys.exit(1 if bad else 0)\n")
    r = subprocess.run([py, "-I", "-c", script, str(root)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr


def test_platform_card_says_when_https_refuses_unknown_names_and_serves_http3(tmp_path):
    host = _alpine(tmp_path)
    assert "https" not in {f["key"] for f in detect(host).as_dict()["features"]}
    host.makedirs("/etc/nginx/conf.d")
    host.write_text("/etc/nginx/conf.d/mas-default-tls.conf",
                    "server {\n    listen 443 ssl default_server;\n    listen 443 quic reuseport default_server;\n"
                    "    ssl_reject_handshake on;\n}\n")
    feat = next(f for f in detect(host).as_dict()["features"] if f["key"] == "https")
    assert feat["ok"] and feat["detail"].startswith("HTTP/3")


def test_a_timer_file_without_systemd_running_renews_nothing(tmp_path):
    """Devuan (sysvinit) or a container: certbot.timer is installed but never fires, so Mas renews itself."""
    from mas.host import FixtureHost
    from mas.renewal import timer
    root = tmp_path / "root"
    (root / "lib/systemd/system").mkdir(parents=True)
    (root / "lib/systemd/system/certbot.timer").write_text("[Timer]\n")
    assert timer(FixtureHost(tmp_path)) is None  # no /run/systemd/system: systemd is not PID 1
    (root / "run/systemd/system").mkdir(parents=True)
    assert timer(FixtureHost(tmp_path)) == "certbot.timer"


def test_sysvinit_services_are_run_with_service(tmp_path):
    """Devuan: init is PID 1 and services are /etc/init.d scripts; nginx is reloaded with `service`."""
    from mas.host import FixtureHost
    from mas.platform import detect_init
    root = tmp_path / "root"
    for rel in ("proc/1", "etc/init.d", "usr/sbin"):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / "proc/1/comm").write_text("init\n")
    assert detect_init(FixtureHost(tmp_path)) == "unknown"  # no `service`: not a sysvinit server Mas knows
    (root / "usr/sbin/service").write_text("")
    assert detect_init(FixtureHost(tmp_path)) == "sysvinit"
    (root / "sbin").mkdir()
    (root / "sbin/rc-service").write_text("")
    assert detect_init(FixtureHost(tmp_path)) == "openrc"  # OpenRC on Devuan uses init as PID 1 too
    w = which_only("service")
    assert translate_argv(["systemctl", "reload", "nginx"], "sysvinit", w) == ["service", "nginx", "reload"]
    assert translate_argv(["systemctl", "is-active", "--quiet", "php8.2-fpm.service"], "sysvinit", w) == \
        ["service", "php8.2-fpm", "status"]
    assert translate_argv(["systemctl", "enable", "nginx"], "sysvinit", w) == \
        ["sh", "-c", 'for s; do update-rc.d "$s" defaults && update-rc.d "$s" enable || exit 1; done', "sh", "nginx"]
    assert translate_argv(["systemctl", "daemon-reload"], "sysvinit", w) == ["true"]
    assert translate_argv(["systemctl", "reload", "-x"], "sysvinit", w) == ["systemctl", "reload", "-x"]
    assert translate_argv(["systemd-run", "--wait", "--pipe", "certbot", "renew"], "sysvinit", w) == ["certbot", "renew"]


def test_enable_and_disable_now_start_and_stop_without_systemd(tmp_path):
    """systemctl enable --now starts the service and disable --now stops it: on OpenRC the first only added it to
    the runlevel and the second left it running (an instance removed by a scale down kept its port)."""
    import subprocess
    w = lambda name: None
    on = translate_argv(["systemctl", "enable", "--now", "mas-app-a.service", "mas-app-a.1.service"], "openrc", w)
    assert on == ["sh", "-c", 'for s; do rc-update add "$s" default && rc-service "$s" start || exit 1; done',
                  "sh", "mas-app-a", "mas-app-a.1"]
    off = translate_argv(["systemctl", "disable", "--now", "redis"], "sysvinit", w)
    assert off == ["sh", "-c", 'for s; do service "$s" stop; update-rc.d "$s" disable || exit 1; done', "sh", "redis"]
    # the script really runs both commands for every name, which stay arguments (never shell code)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "log"
    for tool in ("rc-update", "rc-service"):
        (bin_ / tool).write_text(f'#!/bin/sh\necho {tool} "$@" >> {log}\n')
        (bin_ / tool).chmod(0o755)
    import os
    odd = translate_argv(["systemctl", "enable", "--now", "a", "b"], "openrc", w)
    subprocess.run(odd, check=True, env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"})
    assert log.read_text().splitlines() == ["rc-update add a default", "rc-service a start",
                                            "rc-update add b default", "rc-service b start"]
    # a name that is not a plain service name is never translated
    assert translate_argv(["systemctl", "enable", "--now", "a;reboot"], "openrc", w)[0] == "systemctl"


# -- sysvinit services (Devuan) --------------------------------------------------------------------------------


def _devuan_app(tmp_path):
    """A fixture server on sysvinit running an app Mas deployed: its loop (pid 7000) and its node process on 7100."""
    from mas import templates
    dest = server.build(tmp_path / "srv")
    root = dest / "root"
    server._proc(root, 7000, name="sh", argv=["/bin/sh", "-c", "while :; do …; done", "mas-supervise:mas-app-demo"],
                 cwd="/srv/mas/apps/demo/current", uid=998)
    server._proc(root, 7001, name="node", argv=["node", "server.js"], cwd="/srv/mas/apps/demo/current", uid=998,
                 ppid=7000)
    ss = dest / "commands" / "ss-tcp.txt"
    ss.write_text(ss.read_text() + 'LISTEN 0 511 127.0.0.1:7100 0.0.0.0:* users:(("node",pid=7001,fd=20))\n')
    host = FixtureHost(dest)
    host._init = "sysvinit"
    host.write_text("/etc/init.d/mas-app-demo", templates.sysv_unit(
        "mas-app-demo", "demo", "acme/demo", "mas-demo", "/srv/mas/apps/demo/current", "/etc/mas/apps/demo.env.sh",
        7100, "/usr/bin:/bin", "node server.js", "/var/log/mas/mas-app-demo.log"), mode=0o755)
    host.write_text("/run/mas-app-demo.pid", "7000\n")
    host.write_text("/var/log/mas/mas-app-demo.log", "listening on 7100\n")
    host.write_text("/etc/init.d/cron", "#!/bin/sh\n")
    host.write_text("/run/cron.pid", "700\n")  # an OS service: never listed
    host.write_text("/etc/init.d/stale", "#!/bin/sh\n")
    host.write_text("/run/stale.pid", "999999\n")  # no such process: stopped
    return host


def test_sysvinit_services_are_found_and_driven_with_service(tmp_path):
    """Devuan: an app Mas deployed is a service of its own (logs, restart, at boot), not an unknown process."""
    from mas.collectors import sysvinit
    from mas.logs import get_logs
    host = _devuan_app(tmp_path)
    found = {s.name: s for s in sysvinit.collect(ScanContext(host))}
    assert set(found) == {"mas-app-demo"}
    demo = found["mas-app-demo"]
    assert (demo.main_pid, demo.user, demo.working_directory) == (7000, "mas-demo", "/srv/mas/apps/demo/current")
    assert demo.log_paths == ["/var/log/mas/mas-app-demo.log"] and demo.description == "Mas app demo"

    services = scan(host, Config()).services
    svc = next(s for s in services if s.unit == "mas-app-demo")
    assert svc.manager == Manager.SYSVINIT and svc.user == "mas-demo"
    assert not [s for s in services if s.manager == Manager.UNKNOWN and s.name == "node"]
    assert {"start", "stop", "restart", "enable", "disable"} <= set(available_actions(svc))
    assert host._argv(_command(host, svc, "restart")) == ["service", "mas-app-demo", "restart"]
    assert host._argv(_command(host, svc, "enable"))[:2] == ["sh", "-c"]
    assert [s.lines for s in get_logs(host, svc)] == [["listening on 7100"]]
    bad = Service(id="x", name="x", manager=Manager.SYSVINIT, unit="-x;reboot")
    with pytest.raises(Exception):
        _command(host, bad, "start")


def test_sysvinit_collector_does_nothing_elsewhere(host):
    from mas.collectors import sysvinit
    assert sysvinit.collect(ScanContext(host)) == []


# -- runit (Void Linux, Artix) ---------------------------------------------------------------------------------


def test_runit_is_detected_and_void_is_a_family(tmp_path):
    from mas.host import FixtureHost
    from mas.platform import FAMILIES, PACKAGE_MANAGERS, detect_init
    root = tmp_path / "root"
    (root / "proc/1").mkdir(parents=True)
    (root / "proc/1/comm").write_text("runit\n")
    assert detect_init(FixtureHost(tmp_path)) == "runit"
    (root / "proc/1/comm").write_text("init\n")  # a container: runit runs under another PID 1
    assert detect_init(FixtureHost(tmp_path)) == "unknown"
    (root / "run/runit").mkdir(parents=True)
    (root / "usr/bin").mkdir(parents=True)
    (root / "usr/bin/sv").write_text("")
    assert detect_init(FixtureHost(tmp_path)) == "runit"
    assert "void" in FAMILIES and PACKAGE_MANAGERS["void"] == "xbps"


def test_runit_services_are_driven_with_sv_and_links(tmp_path):
    """systemctl on runit: sv on the service's folder once runsv watches it; enable links the folder of /etc/sv into
    the service folder, disable stops the service then removes the link. Names stay arguments, never shell code."""
    import os
    import subprocess
    from mas.platform import RUNIT_DIRS
    w = lambda name: None
    assert translate_argv(["systemctl", "daemon-reload"], "runit", w) == ["true"]
    assert translate_argv(["systemctl", "enable", "--now", "a;reboot"], "runit", w)[0] == "systemctl"
    service, sv_dir = tmp_path / "service", tmp_path / "sv"
    for name in ("a", "b"):
        (sv_dir / name).mkdir(parents=True)
    service.mkdir()
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "log"
    (bin_ / "sv").write_text(f'#!/bin/sh\n[ -d "$2" ] || exit 1\necho sv "$@" >> {log}\n'
                            '[ "$1" != status ] || echo "run: $2: (pid 9) 3s"\n')
    (bin_ / "sv").chmod(0o755)

    def run(argv):
        assert argv[:2] == ["sh", "-c"] and argv[2].startswith(RUNIT_DIRS)
        script = argv[2].replace(RUNIT_DIRS, f"r={service}; ").replace("d=/etc/sv;", f"d={sv_dir};")
        env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"}
        return subprocess.run([*argv[:2], script, *argv[3:]], env=env, timeout=30).returncode

    for name in ("a", "b"):  # runsv answers at once
        (sv_dir / name / "supervise").mkdir()
        (sv_dir / name / "supervise/ok").write_text("")
    assert run(translate_argv(["systemctl", "enable", "--now", "a.service", "b"], "runit", w)) == 0
    assert os.readlink(service / "a") == str(sv_dir / "a") and os.readlink(service / "b") == str(sv_dir / "b")
    assert log.read_text().splitlines() == [f"sv start {service}/a", f"sv start {service}/b"]
    assert run(translate_argv(["systemctl", "is-active", "--quiet", "a"], "runit", w)) == 0
    assert run(translate_argv(["systemctl", "reload", "nginx"], "runit", w)) != 0  # no such service: waits, fails
    log.write_text("")
    assert run(translate_argv(["systemctl", "disable", "--now", "a"], "runit", w)) == 0
    assert not (service / "a").exists() and (sv_dir / "a/supervise/ok").exists()
    assert log.read_text().splitlines() == [f"sv stop {service}/a"]


def test_runit_services_are_found_and_driven_with_sv(tmp_path):
    """Void: an app Mas deployed is a runit service (logs, restart, enable), read from supervise/ without running sv."""
    from mas import templates
    from mas.collectors import runit
    from mas.logs import get_logs
    dest = server.build(tmp_path / "srv")
    root = dest / "root"
    server._proc(root, 6999, name="runsv", argv=["runsv", "mas-app-demo"], cwd="/etc/sv/mas-app-demo",
                 uid=0)
    server._proc(root, 7001, name="node", argv=["node", "server.js"], cwd="/srv/mas/apps/demo/current", uid=998,
                 ppid=6999)
    ss = dest / "commands" / "ss-tcp.txt"
    ss.write_text(ss.read_text() + 'LISTEN 0 511 127.0.0.1:7100 0.0.0.0:* users:(("node",pid=7001,fd=20))\n')
    host = FixtureHost(dest)
    host._init = "runit"
    run = templates.runit_unit("demo", "acme/demo", "mas-demo", "/srv/mas/apps/demo/current",
                               "/etc/mas/apps/demo.env.sh", 7100, "/usr/bin:/bin", "node server.js",
                               "/var/log/mas/mas-app-demo.log")
    host.write_text("/var/service/mas-app-demo/run", run, mode=0o755)  # the link to /etc/sv/mas-app-demo
    host.write_text("/var/service/mas-app-demo/supervise/stat", "run\n")
    host.write_text("/var/service/mas-app-demo/supervise/pid", "7001\n")
    host.write_text("/var/log/mas/mas-app-demo.log", "listening on 7100\n")
    host.write_text("/var/service/sshd/supervise/stat", "run\n")  # an OS service: never listed
    host.write_text("/var/service/worker/supervise/stat", "down\n")  # stopped with sv down
    host.write_text("/var/service/flappy/supervise/stat", "finish\n")  # exited, runsv starts it again
    found = {s.name: s for s in runit.collect(ScanContext(host))}
    assert set(found) == {"mas-app-demo", "flappy"} and found["flappy"].state == "crashed"
    demo = found["mas-app-demo"]
    assert (demo.main_pid, demo.user, demo.working_directory) == (7001, "mas-demo", "/srv/mas/apps/demo/current")
    assert demo.log_paths == ["/var/log/mas/mas-app-demo.log"]

    services = scan(host, Config()).services
    svc = next(s for s in services if s.unit == "mas-app-demo")
    assert svc.manager == Manager.RUNIT and svc.user == "mas-demo"
    assert not [s for s in services if s.manager == Manager.UNKNOWN and s.name == "node"]
    assert {"start", "stop", "restart", "enable", "disable"} <= set(available_actions(svc))
    restart = host._argv(_command(host, svc, "restart"))
    assert restart[:2] == ["sh", "-c"] and "sv restart" in restart[2] and restart[-1] == "mas-app-demo"
    assert [s.lines for s in get_logs(host, svc)] == [["listening on 7100"]]
    bad = Service(id="x", name="x", manager=Manager.RUNIT, unit="-x;reboot")
    with pytest.raises(Exception):
        _command(host, bad, "start")
    host._init = "systemd"
    assert runit.collect(ScanContext(host)) == []


# -- dinit (Artix, Chimera Linux) ------------------------------------------------------------------------------


def test_dinit_is_detected_and_driven_with_dinitctl(tmp_path):
    from mas.host import FixtureHost
    from mas.platform import detect_init
    root = tmp_path / "root"
    (root / "proc/1").mkdir(parents=True)
    (root / "proc/1/comm").write_text("dinit\n")
    assert detect_init(FixtureHost(tmp_path)) == "dinit"
    w = lambda name: None
    assert translate_argv(["systemctl", "reload", "nginx"], "dinit", w) == ["dinitctl", "--quiet", "signal", "HUP", "nginx"]
    assert translate_argv(["systemctl", "is-active", "--quiet", "a.service"], "dinit", w) == ["dinitctl", "is-started", "a"]
    assert translate_argv(["systemctl", "daemon-reload"], "dinit", w) == ["true"]
    # enable starts it already; a changed service file is read again before a restart
    enable = translate_argv(["systemctl", "enable", "--now", "a", "b"], "dinit", w)
    assert enable[:2] == ["sh", "-c"] and enable[3:] == ["sh", "a", "b"] and enable[2].count("dinitctl") == 2
    restart = translate_argv(["systemctl", "restart", "mas-app-x.service"], "dinit", w)
    assert restart[:2] == ["sh", "-c"] and restart[-1] == "mas-app-x"
    assert restart[2].index("reload") < restart[2].index("restart")
    assert translate_argv(["systemctl", "start", "a;reboot"], "dinit", w)[0] == "systemctl"


def test_dinit_services_are_found_and_driven_with_dinitctl(tmp_path):
    """Artix with dinit: an app Mas deployed is a dinit service (logs, restart, enable) with its user and folder."""
    from mas import templates
    from mas.collectors import dinit
    from mas.logs import get_logs
    dest = server.build(tmp_path / "srv")
    root = dest / "root"
    server._proc(root, 7001, name="node", argv=["node", "server.js"], cwd="/srv/mas/apps/demo/current", uid=998)
    ss = dest / "commands" / "ss-tcp.txt"
    ss.write_text(ss.read_text() + 'LISTEN 0 511 127.0.0.1:7100 0.0.0.0:* users:(("node",pid=7001,fd=20))\n')
    commands = json.loads((dest / "commands.json").read_text())
    commands["dinitctl --system list"] = {"output": "[[+]     ] boot\n[{+}     ] mas-app-demo (pid: 7001)\n"
                                                    "[{+}     ] logind (pid: 300)\n[{+}     ] redis (pid: 400)\n"
                                                    "[     {-}] broken (exit status: 1)\n"}
    (dest / "commands.json").write_text(json.dumps(commands))
    host = FixtureHost(dest)
    host._init = "dinit"
    run = templates.runit_unit("demo", "acme/demo", "mas-demo", "/srv/mas/apps/demo/current",
                               "/etc/mas/apps/demo.env.sh", 7100, "/usr/bin:/bin", "node server.js",
                               "/var/log/mas/mas-app-demo.log", init="dinit")
    host.write_text("/etc/mas/dinit/mas-app-demo.run", run)
    host.write_text("/etc/dinit.d/mas-app-demo", templates.dinit_service("demo", "acme/demo",
                                                                        "/etc/mas/dinit/mas-app-demo.run"))
    host.write_text("/usr/lib/dinit.d/redis", "type = process\ncommand = /usr/bin/redis-server\n"
                                              "logfile = /var/log/dinit/redis.log\n")
    host.write_text("/var/log/mas/mas-app-demo.log", "listening on 7100\n")
    found = {s.name: s for s in dinit.collect(ScanContext(host))}
    assert set(found) == {"mas-app-demo", "redis"} and found["redis"].log_paths == ["/var/log/dinit/redis.log"]
    demo = found["mas-app-demo"]
    assert (demo.main_pid, demo.user, demo.working_directory) == (7001, "mas-demo", "/srv/mas/apps/demo/current")
    assert demo.log_paths == ["/var/log/mas/mas-app-demo.log"]

    services = scan(host, Config()).services
    svc = next(s for s in services if s.unit == "mas-app-demo")
    assert svc.manager == Manager.DINIT and svc.user == "mas-demo"
    assert {"start", "stop", "restart", "enable", "disable"} <= set(available_actions(svc))
    assert host._argv(_command(host, svc, "stop")) == ["dinitctl", "--quiet", "stop", "mas-app-demo"]
    assert [s.lines for s in get_logs(host, svc)] == [["listening on 7100"]]
    host._init = "runit"
    assert dinit.collect(ScanContext(host)) == []


def test_dinit_enable_and_disable_do_not_fail_when_already_done(tmp_path):
    """dinitctl refuses to enable a service already enabled (every deploy after the first did): Mas then starts it."""
    import os
    import subprocess
    w = lambda name: None
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log, boot = tmp_path / "log", tmp_path / "boot.d"
    boot.mkdir()
    (bin_ / "dinitctl").write_text(f'#!/bin/sh\necho "$@" >> {log}\n'
                                   f'case "$2" in enable) [ ! -e {boot}/"$3" ] && ln -s x {boot}/"$3" ;;\n'
                                   f'disable) [ -L {boot}/"$3" ] && rm {boot}/"$3" ;; *) exit 0 ;; esac\n')
    (bin_ / "dinitctl").chmod(0o755)

    def run(argv):
        script = argv[2].replace("/etc/dinit.d/boot.d", str(boot))
        env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"}
        return subprocess.run([*argv[:2], script, *argv[3:]], env=env, timeout=30).returncode

    assert run(translate_argv(["systemctl", "enable", "a", "b"], "dinit", w)) == 0
    assert run(translate_argv(["systemctl", "enable", "a"], "dinit", w)) == 0  # already: started
    assert log.read_text().splitlines()[-2:] == ["--quiet enable a", "--quiet start a"]
    assert run(translate_argv(["systemctl", "disable", "--now", "a"], "dinit", w)) == 0
    assert run(translate_argv(["systemctl", "disable", "--now", "a"], "dinit", w)) == 0  # already: fine
    assert not (boot / "a").exists() and (boot / "b").is_symlink()
