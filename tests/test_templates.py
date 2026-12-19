"""Generated nginx sites."""

from __future__ import annotations

import re

from mas import templates


def test_every_site_of_mas_compresses_text_the_same_way_on_every_system():
    for https in (False, True):
        site = templates.vhost("a", "a.example.com", "", https)
        assert site.count("    gzip on;") == 1 and "gzip_vary on;" in site and "gzip_proxied any;" in site
        assert "application/javascript" in site and "image/svg+xml" in site


def test_javascript_modules_get_their_type_on_every_distribution():
    distro = "\ntypes {\n    text/html  html htm shtml;\n    application/javascript  js;\n}\n"
    mime = templates.mas_mime(distro)
    assert "    application/javascript mjs;\n" in mime and "application/manifest+json webmanifest;" in mime
    assert mime.count("{") == 1 and mime.rstrip().endswith("}") and "text/html  html htm shtml;" in mime
    complete = "types {\n    application/javascript js mjs;\n    application/manifest+json webmanifest;\n}\n"
    assert templates.mas_mime(complete) is None  # nothing missing: the sites keep the distribution's types
    assert templates.mas_mime("") is None and templates.mas_mime("garbage") is None
    assert "include /etc/nginx/mas-mime[.]types;" in templates.vhost("a", "a.example.com", "", True)


def test_http2_is_written_the_way_this_nginx_wants_it():
    assert templates.nginx_version("nginx version: nginx/1.25.3\n") == (1, 25, 3)
    assert templates.nginx_version("nginx version: openresty/1.21.4.1") is None
    old = templates.adapt(templates.HTTPS_SERVERS, True, False)
    assert "listen 443 ssl http2;" in old and "http2 on;" not in old
    new = templates.adapt(templates.HTTPS_SERVERS, True, True)
    assert "http2" not in new.replace("http2 on;", "")
    assert new.count("http2 on;") == 1 and "listen [::]:443 ssl;" in new and "listen 443 ssl;" in new
    no6 = templates.adapt(templates.HTTPS_SERVERS, False, True)
    assert "[::]" not in no6 and no6.count("http2 on;") == 1
    # the dashboard's site too (one http2 on per server block, never two)
    from pathlib import Path
    dash = templates.adapt(Path("deploy/nginx-mas.conf").read_text(), True, True)
    for block in dash.split("server {")[1:]:
        assert block.count("http2 on;") <= 1
    assert "http2 on;" in dash and "ssl http2" not in dash
    templates.HTTP2_DIRECTIVE["on"] = True
    try:
        assert "http2 on;" in templates.vhost("a", "a.example.com", "", True)
    finally:
        templates.HTTP2_DIRECTIVE["on"] = False


def test_an_app_does_not_see_the_processes_of_the_others():
    unit = templates.UNIT
    for line in ("ProtectProc=invisible", "ProtectHostname=yes", "RestrictRealtime=yes", "SystemCallArchitectures=native",
                 "NoNewPrivileges=yes", "PrivateTmp=yes"):
        assert f"\n{line}\n" in unit
    assert "RestrictNamespaces" not in unit and "ProcSubset" not in unit  # Chromium's sandbox, os.cpus() of Node


def _deployer(tmp_path, dump: str, version: str = "nginx version: nginx/1.22.1\n"):
    from mas.deploy import Deployer
    from mas.host import FixtureHost

    class Db:
        path = str(tmp_path / "mas.db")
    host = FixtureHost(tmp_path / "root")
    host.makedirs("/etc/nginx/conf.d")
    host._commands = {"nginx -v": {"stderr": version}, "nginx -T": {"output": dump}, "nginx -t": {"returncode": 0},
                      "systemctl reload nginx": {"returncode": 0}}
    d = Deployer.__new__(Deployer)
    d.host, d.db, d.front = host, Db(), None
    return d, host


def test_https_for_an_unknown_name_shows_no_certificate(tmp_path):
    site = "server { listen 443 ssl; listen [::]:443 ssl; server_name shop.example.com; }\n"
    d, host = _deployer(tmp_path, site)
    assert d.ensure_default_tls()
    written = host.read_text(templates.DEFAULT_TLS_PATH)
    assert "listen 443 ssl default_server;" in written and "listen [::]:443 ssl default_server;" in written
    assert "ssl_reject_handshake on;" in written
    assert not d.ensure_default_tls()  # already there
    # another default server on 443 (commented ones do not count): theirs stays
    d, host = _deployer(tmp_path / "b", "# listen 443 ssl default_server;\n" + site.replace("443 ssl;", "443 ssl default_server;", 1))
    assert not d.ensure_default_tls() and not host.exists(templates.DEFAULT_TLS_PATH)
    # nginx does not hold 443: no new listen that could collide with another program
    d, host = _deployer(tmp_path / "c", "server { listen 80; }\n")
    assert not d.ensure_default_tls()
    # nginx older than 1.19.4 has no ssl_reject_handshake
    d, host = _deployer(tmp_path / "d", site, "nginx version: nginx/1.18.0\n")
    assert not d.ensure_default_tls()
    d, host = _deployer(tmp_path / "e", "# configuration file /etc/nginx/nginx.conf:\n" + site)
    assert d.ensure_default_tls()


def test_security_headers_only_when_the_app_sends_none():
    for https in (False, True):
        text = templates.vhost("a", "a.test", "", https)
        assert "add_header X-Content-Type-Options $mas_nosniff always;" in text
        assert "add_header Referrer-Policy $mas_referrer_policy always;" in text
    maps = templates.UPGRADE_MAP
    assert "map $upstream_http_x_content_type_options $mas_nosniff" in maps
    assert "map $upstream_http_referrer_policy $mas_referrer_policy" in maps


def test_http3_where_nginx_has_the_module(tmp_path):
    site = "server { listen 443 ssl; listen [::]:443 ssl; server_name shop.example.com; }\n"
    build = {"stderr": "nginx version: nginx/1.26.3\nconfigure arguments: --with-http_ssl_module --with-http_v3_module\n"}
    d, host = _deployer(tmp_path, site, "nginx version: nginx/1.26.3\n")
    host._commands["nginx -V"] = build
    assert d.ensure_default_tls() and d.quic()
    written = host.read_text(templates.DEFAULT_TLS_PATH)
    assert "listen 443 quic reuseport default_server;" in written and "listen [::]:443 quic reuseport default_server;" in written
    # a site of the administrator already holds the QUIC socket: a second reuseport would stop nginx
    d, host = _deployer(tmp_path / "b", site + "server { listen 443 quic reuseport; }\n", "nginx version: nginx/1.26.3\n")
    host._commands["nginx -V"] = build
    assert d.ensure_default_tls() and not d.quic()
    # no module (Ubuntu 24.04's 1.24, Debian 12's 1.22): no QUIC at all
    d, host = _deployer(tmp_path / "c", site, "nginx version: nginx/1.24.0\n")
    host._commands["nginx -V"] = {"stderr": "configure arguments: --with-http_v2_module\n"}
    assert d.ensure_default_tls() and not d.quic()

    for h2 in (False, True):
        templates.HTTP2_DIRECTIVE["on"] = h2
        try:
            text = templates.vhost("a", "a.test", "", True, quic=True)
        finally:
            templates.HTTP2_DIRECTIVE["on"] = False
        https = text[text.index("listen 443 ssl"):]
        assert "listen 443 quic;" in https and "listen [::]:443 quic;" in https
        assert https.count("add_header Alt-Svc") == 1 and "reuseport" not in https
        assert ("http2 on;" in https) == h2 and ("ssl http2;" in https) != h2
    plain = templates.vhost("a", "a.test", "", False, quic=True)
    assert "quic" not in plain and "Alt-Svc" not in plain  # HTTP only (behind a front, no certificate yet)


def test_logs_of_mas_do_not_grow_for_ever(tmp_path):
    from mas.deploy import Deployer, ReleaseLog
    shared = tmp_path / "logs" / "nginx.log"
    shared.parent.mkdir()
    shared.write_bytes(b"x" * (ReleaseLog.MAX_BYTES + 1))
    log = ReleaseLog(shared)
    log.line("fresh")
    log.close()
    assert shared.read_text().endswith("fresh\n") and (tmp_path / "logs" / "nginx.log.1").stat().st_size > ReleaseLog.MAX_BYTES

    d = Deployer.__new__(Deployer)
    d.data_dir = tmp_path
    folder = tmp_path / "logs" / "shop"
    folder.mkdir()
    for rid in range(1, 131):
        (folder / f"{rid}.log").write_text("build")
    (folder / "notes.txt").write_text("kept")
    d._prune_logs("shop")
    left = sorted(int(n.name[:-4]) for n in folder.glob("*.log"))
    assert left == list(range(31, 131)) and (folder / "notes.txt").exists()


def test_audit_log_keeps_its_lines_for_the_configured_time(tmp_path):
    from mas.config import load_config
    from mas.db import Database
    db = Database(tmp_path / "mas.db")
    for i in range(12):
        db.audit("bot", "login", False, detail=str(i))
    with db.tx() as c:
        c.execute("UPDATE audit_log SET at = '2024-01-01T00:00:00+00:00' WHERE detail IN ('0','1','2','3','4','5','6')")
    assert db.prune_audit("2025-01-01T00:00:00+00:00", batch=3) == 7
    with db.tx() as c:
        assert c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 5
    from mas.host import Host
    (tmp_path / "c.toml").write_text("[server]\naudit_days = 0\n")
    assert load_config(Host(), str(tmp_path / "c.toml")).audit_days == 0


def test_https_sites_resume_sessions_without_tickets():
    text = templates.vhost("a", "a.test", "", True)
    assert "ssl_session_tickets off;" in text and "ssl_session_cache shared:MasApps:10m;" in text


def test_nginx_lets_the_policy_of_mas_reach_the_browser():
    """Mas gives hosted files and imported maintenance pages a sandbox policy: nginx must not put the dashboard's
    own (scripts allowed) in its place, or a script in an imported page would run as the signed-in administrator."""
    from pathlib import Path
    conf = Path("deploy/nginx-mas.conf").read_text()
    assert "proxy_hide_header Content-Security-Policy" not in conf
    assert "add_header Content-Security-Policy $mas_dashboard_csp always;" in conf
    fallback = re.search(r"map \$upstream_http_content_security_policy \$mas_dashboard_csp \{\n\s+\"\" \"([^\"]+)\";"
                         r"\n\s+default \"\";\n\}", conf)
    assert fallback and "frame-ancestors 'self'" in fallback.group(1)
