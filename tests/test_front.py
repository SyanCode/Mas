"""nginx behind Caddy or Apache (mas.front)."""

from __future__ import annotations

import pytest
from test_deploy import SHA1, deploy_once, env  # noqa: F401 - the deploy fixture

from mas import templates
from mas.front import (CADDY_IMPORT, CADDYFILE, REALIP_PATH, Front, FrontError, apache_site, behind,
                       blocking_sites, caddy_site, outdated_files, stock_default, switch)

DASHBOARD = "server {\n    listen 443 ssl;\n    server_name mas.example.com;\n}\n"


def test_an_nginx_site_behind_the_front_server():
    site = templates.vhost("web", "web.example.com", templates.proxy_body(7100, "/srv/mas/pages"), False)
    out = behind(site, 8088)
    assert "listen 127.0.0.1:8088;" in out and "listen 80" not in out and "[::]:80" not in out
    assert "X-Forwarded-Proto $mas_forwarded_proto" in out and "$scheme" not in out.split("X-Forwarded-Proto", 1)[1][:20]


def test_apache_sites_before_and_after_the_certificate():
    plain = apache_site(["shop.example.com", "www.shop.example.com"], 8088, None)
    assert "<VirtualHost *:80>" in plain and "ProxyPass / http://127.0.0.1:8088/ upgrade=websocket" in plain
    assert "ServerAlias www.shop.example.com" in plain and ":443" not in plain
    tls = apache_site(["shop.example.com"], 8088, "/etc/letsencrypt/live/shop.example.com")
    assert "Redirect permanent / https://shop.example.com/" in tls and "SSLCertificateFile /etc/letsencrypt/live/shop.example.com/fullchain.pem" in tls
    assert 'X-Forwarded-Proto "https"' in tls


def test_caddy_files_are_checked_and_put_back_when_refused(env):  # noqa: F811
    host, db = env["host"], env["db"]
    front = Front(host, db)
    with pytest.raises(FrontError, match="Caddy is not installed"):
        front.configure("caddy")
    host.write_text(CADDYFILE, "{\n    email a@example.com\n}\n\nother.example.org {\n    respond \"hi\"\n}\n")
    front.configure("caddy", 8088)
    assert "set_real_ip_from 127.0.0.1;" in host.read_text(REALIP_PATH)
    host._commands = {"caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile": {"output": "Valid"}, **host._commands}
    path = front.site("web", ["web.example.com", "www.web.example.com"])
    written = host.read_text(path)
    assert written.startswith("# Written by Mas: web.example.com → its nginx. Changes are overwritten.\n"
                              "web.example.com, www.web.example.com {\n")
    assert "reverse_proxy 127.0.0.1:8088 {\n        header_up X-Real-IP {remote_host}\n    }" in written
    assert CADDY_IMPORT in host.read_text(CADDYFILE) and "other.example.org" in host.read_text(CADDYFILE)
    assert ["systemctl", "reload", "caddy"] in host.executed
    # Caddy refuses the next version: the previous one stays, nothing reloads
    host._commands["caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile"] = {"returncode": 1, "output": "bad"}
    with pytest.raises(FrontError, match="refused"):
        front.site("web", ["web.example.com", "new.example.com"])
    assert "new.example.com" not in host.read_text(path)
    # a site of Caddy that is not ours is a conflict
    assert front.conflict("other.example.org") == CADDYFILE and front.conflict("web.example.com") is None
    front.configure("off")
    assert front.get() is None and not host.exists(REALIP_PATH)


def test_an_app_deploys_behind_caddy(env):  # noqa: F811
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host.write_text(CADDYFILE, "{\n}\n")
    deployer.front = Front(host, db)
    deployer.front.configure("caddy", 8088)
    deployer.health_check = lambda url, h, t: (True, "HTTP 200")
    rid, ok = deploy_once(env, SHA1)
    log = deployer.log_path("web", rid).read_text()
    assert ok, log
    vhost = host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    assert "listen 127.0.0.1:8088;" in vhost and "listen 443" not in vhost and "ssl_certificate" not in vhost
    assert "web.example.com" in host.read_text("/etc/caddy/mas/web.caddy")
    assert not any(a[:2] == ["certbot", "certonly"] or "certbot" in a for a in host.executed)  # Caddy does HTTPS
    deployer.remove_app("web")
    assert not host.exists("/etc/caddy/mas/web.caddy")


def test_behind_caddy_the_acme_server_of_the_config_is_the_one_caddy_asks(env):  # noqa: F811
    import os
    from dataclasses import replace
    host, db, config = env["host"], env["db"], env["deployer"].config
    host.write_text(CADDYFILE, "{\n}\n")
    host._commands = {"caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile": {"output": "Valid"}, **host._commands}
    # nothing set: Caddy's own default, no file
    front = Front(host, db, config)
    front.configure("caddy", 8088)
    assert "import" not in host.read_text(front.site("web", ["web.example.com"])).split("{", 1)[1]
    assert not host.exists("/etc/caddy/mas-acme.conf")
    # another CA with an account binding: every site imports a file only root and Caddy's group read
    front.config = replace(config, acme_server="https://ca.example.net/acme/directory", acme_eab_kid="kid-1",
                           acme_eab_hmac_key="c2VjcmV0LWhtYWM", letsencrypt_email="ops@example.com")
    host.executed.clear()
    site = host.read_text(front.site("web", ["web.example.com"]))
    assert "web.example.com {\n    import /etc/caddy/mas-acme.conf\n" in site and "c2VjcmV0" not in site
    tls = host.read_text("/etc/caddy/mas-acme.conf")
    assert "issuer acme {\n        dir https://ca.example.net/acme/directory\n        eab kid-1 c2VjcmV0LWhtYWM\n" in tls
    assert "email ops@example.com" in tls
    assert os.stat(host.real("/etc/caddy/mas-acme.conf")).st_mode & 0o007 == 0
    assert ["systemctl", "reload", "caddy"] in host.executed
    # the server changes, the sites do not: Caddy still reloads to use it
    front.config = replace(front.config, acme_server="https://other.example.net/dir", acme_eab_kid="",
                           acme_eab_hmac_key="")
    host.executed.clear()
    front.site("web", ["web.example.com"])
    assert "dir https://other.example.net/dir" in host.read_text("/etc/caddy/mas-acme.conf")
    assert "eab" not in host.read_text("/etc/caddy/mas-acme.conf")
    assert ["systemctl", "reload", "caddy"] in host.executed
    # unset: the file stays (sites import it) but says nothing, Caddy's default again
    front.config = replace(front.config, acme_server="")
    front.site("web", ["web.example.com"])
    assert "tls" not in host.read_text("/etc/caddy/mas-acme.conf").split("\n", 1)[1]
    # a value that would break out of the Caddyfile is refused
    front.config = replace(front.config, acme_server="https://ca.example.net/x}\nimport /etc/shadow")
    with pytest.raises(FrontError, match="acme_server"):
        front.site("web", ["web.example.com"])


def test_switching_refuses_foreign_sites_then_moves_every_site(env):  # noqa: F811
    host, db, deployer = env["host"], env["db"], env["deployer"]
    host.write_text(CADDYFILE, "{\n}\n")
    front = Front(host, db)
    deployer.front = front
    if blocking_sites(host):  # the fake server serves sites of its own on 80/443
        with pytest.raises(FrontError, match="not apps of Mas"):
            switch(front, deployer, None, "caddy", 8088, 7070, log=lambda *_: None)
        assert front.get() is None  # nothing changed
        for f in host.glob("/etc/nginx/sites-enabled/*") + host.glob("/etc/nginx/conf.d/*.conf"):
            host.remove(f)
    host.write_text("/etc/nginx/sites-enabled/mas.conf", DASHBOARD)
    deployer.health_check = lambda url, h, t: (True, "HTTP 200")
    deploy_once(env, SHA1)
    done = switch(front, deployer, None, "caddy", 8088, 7070, log=lambda *_: None)
    assert any("dashboard mas.example.com" in d for d in done) and any(d.startswith("web:") for d in done)
    assert "reverse_proxy 127.0.0.1:7070" in host.read_text("/etc/caddy/mas/dashboard.caddy")  # straight to Mas
    assert not host.exists("/etc/nginx/sites-enabled/mas.conf") and host.exists("/etc/nginx/sites-enabled/mas.conf.mas-front-off")
    assert "listen 127.0.0.1:8088;" in host.read_text("/etc/nginx/sites-available/mas-app-web.conf")
    # and back: nginx serves the dashboard again, the files of Mas leave Caddy
    switch(front, deployer, None, None, 8088, 7070, log=lambda *_: None)
    assert host.exists("/etc/nginx/sites-enabled/mas.conf") and not host.exists("/etc/caddy/mas/web.caddy")
    assert "listen 80;" in host.read_text("/etc/nginx/sites-available/mas-app-web.conf")


def test_health_follows_the_front_mode(tmp_path):
    import server

    from mas.collectors.ports import ListeningSocket
    from mas.health import check_nginx
    from mas.host import FixtureHost
    host = FixtureHost(server.build(tmp_path / "srv"))
    caddy = [ListeningSocket(443, "0.0.0.0", "caddy", [10])]
    front = {"server": "caddy", "port": 8088}
    titles = [c.title for c in check_nginx(host, [], caddy, front)]
    assert "nginx does not listen on 127.0.0.1:8088" in titles and not any("web ports" in t for t in titles)
    ok = caddy + [ListeningSocket(8088, "127.0.0.1", "nginx", [11])]
    assert not [c for c in check_nginx(host, [], ok, front) if "8088" in c.title]


def test_the_front_server_sets_the_visitor_address_itself(tmp_path):
    """The dashboard goes straight from Caddy / Apache to Mas, which believes X-Real-IP from them: a visitor's own
    X-Real-IP must never get through (it would dodge the sign-in limits per address), nor a CF-Connecting-IP
    unless the connection comes from Cloudflare (nginx reads it when the Cloudflare snippet is installed)."""
    caddy = caddy_site(["mas.example.com"], 7070)
    assert "header_up X-Real-IP {remote_host}" in caddy
    assert "@not_cloudflare not remote_ip 173.245.48.0/20 " in caddy and "2606:4700::/32" in caddy
    assert "request_header @not_cloudflare -CF-Connecting-IP" in caddy
    for cert in (None, "/etc/letsencrypt/live/mas.example.com"):
        apache = apache_site(["mas.example.com"], 7070, cert)
        assert apache.count('RequestHeader set X-Real-IP "expr=%{REMOTE_ADDR}"') == 1
        assert "<If \"! (-R '173.245.48.0/20' || " in apache and "RequestHeader unset CF-Connecting-IP" in apache
        assert apache.index("X-Real-IP") < apache.index("ProxyPass ")


def test_health_names_front_files_written_before_the_fix(tmp_path):
    import server

    from mas.db import Database
    from mas.front import CADDY_DIR, SETTING
    from mas.health import run_checks
    from mas.host import FixtureHost
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.set_setting(SETTING, '{"server": "caddy", "port": 8088, "target": 7070}')
    front = Front(host, db)
    host.write_text(f"{CADDY_DIR}/web.caddy", "web.example.com {\n    reverse_proxy 127.0.0.1:8088\n}\n")
    host.write_text(f"{CADDY_DIR}/dashboard.caddy", caddy_site(["mas.example.com"], 7070))
    assert outdated_files(front) == [f"{CADDY_DIR}/web.caddy"]
    found = [c for c in run_checks(host, dns=False, db=db) if "need rewriting" in c.title]
    assert found and found[0].level == "error" and found[0].fix == "sudo mas front caddy"
    host.write_text(f"{CADDY_DIR}/web.caddy", caddy_site(["web.example.com"], 8088))
    assert outdated_files(front) == []
    assert not [c for c in run_checks(host, dns=False, db=db) if "need rewriting" in c.title]


def test_health_watches_the_front_server(tmp_path):
    import server

    from mas.collectors.ports import ListeningSocket
    from mas.db import Database
    from mas.front import SETTING
    from mas.health import check_front
    from mas.host import FixtureHost
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "mas.db")
    db.set_setting(SETTING, '{"server": "caddy", "port": 8088, "target": 7070}')
    front = Front(host, db)
    listening = [ListeningSocket(443, "0.0.0.0", "caddy", [10]), ListeningSocket(8088, "127.0.0.1", "nginx", [11])]

    host._commands = {"systemctl is-active caddy": {"returncode": 0, "output": "active\n"},
                      "caddy validate *": {"returncode": 0}}
    assert check_front(host, front, front.get(), listening) == []

    host._commands = {"systemctl is-active caddy": {"returncode": 3, "output": "failed\n"},
                      "caddy validate *": {"returncode": 1, "stderr": "Error: Caddyfile:12: import file not found"}}
    titles = {c.title: c for c in check_front(host, front, front.get(), listening[1:])}
    assert titles["Caddy is not running"].level == "error" and "failed" in titles["Caddy is not running"].detail
    assert "Caddy does not listen on the web ports" in titles
    assert "Caddyfile:12: import file not found" in titles["Caddy configuration test fails"].detail

    host._commands = {}  # no systemctl, no caddy binary to ask: nothing claimed
    assert [c.title for c in check_front(host, front, front.get(), listening)] == []

    # Apache, as Debian names it
    db.set_setting(SETTING, '{"server": "apache", "port": 8088, "target": 7070}')
    host.makedirs("/etc/apache2")
    host._commands = {"systemctl is-active apache2": {"returncode": 0}, "apachectl configtest": {"returncode": 1,
                      "stderr": "AH00526: Syntax error on line 3"}}
    titles = [c.title for c in check_front(host, front, front.get(), [ListeningSocket(80, "0.0.0.0", "apache2", [5])])]
    assert titles == ["Apache configuration test fails"]


DEBIAN_DEFAULT = """##
# You should look at the following URL's in order to grasp a solid understanding
##
server {
\tlisten 80 default_server;
\tlisten [::]:80 default_server;
\t# SSL configuration
\t# listen 443 ssl default_server;
\troot /var/www/html;
\t# Add index.php to the list if you are using PHP
\tindex index.html index.htm index.nginx-debian.html;
\tserver_name _;
\tlocation / {
\t\t# First attempt to serve request as file
\t\ttry_files $uri $uri/ =404;
\t}
}
"""


def test_the_distribution_welcome_site_is_recognised():
    assert stock_default(DEBIAN_DEFAULT)
    assert stock_default("server {\n    listen 80 default_server;\n    listen [::]:80 default_server;\n"
                         "    location / {\n        return 404;\n    }\n}\n".replace("location / {\n        return 404;\n    }",
                                                                                      "return 404;"))  # Alpine
    for edited in (DEBIAN_DEFAULT.replace("server_name _;", "server_name shop.example.com;"),
                   DEBIAN_DEFAULT.replace("try_files $uri $uri/ =404;", "proxy_pass http://127.0.0.1:3000;"),
                   DEBIAN_DEFAULT.replace("root /var/www/html;", "root /srv/shop;"), ""):
        assert not stock_default(edited)


def test_switching_takes_the_welcome_site_out_and_keeps_its_file(env):  # noqa: F811
    host = env["host"]
    real = host.real("/etc/nginx/sites-available/default")
    import os
    os.makedirs(os.path.dirname(real), exist_ok=True)
    with open(real, "w") as f:
        f.write(DEBIAN_DEFAULT)
    link = host.real("/etc/nginx/sites-enabled/default")
    os.makedirs(os.path.dirname(link), exist_ok=True)
    if os.path.lexists(link):
        os.remove(link)
    os.symlink(real, link)
    from mas.front import disable_stock, stock_sites
    assert "/etc/nginx/sites-enabled/default" in stock_sites(host)
    assert not any("sites-enabled/default" in b for b in blocking_sites(host))
    assert "sites-available" in disable_stock(host, "/etc/nginx/sites-enabled/default")
    assert not os.path.lexists(link) and os.path.exists(real)


def test_apache_modules_are_enabled_and_a_refused_sample_changes_nothing(env):  # noqa: F811
    host = env["host"]
    host.makedirs("/etc/apache2/sites-enabled")
    calls = []
    real_run = host.run

    def run(argv, **kw):
        calls.append(argv)
        if argv[0] in ("apachectl", "apache2ctl"):
            from mas.host import CommandResult
            return CommandResult(1, "", "Invalid command 'RequestHeader'")
        return real_run(argv, **kw)
    host.run = run
    front = Front(host, env["db"])
    with pytest.raises(FrontError, match="refuses the sites Mas would write"):
        front.prepare("apache", 8088)
    assert ["a2enmod", "headers"] in calls and ["a2enmod", "proxy_http"] in calls
    assert not host.exists("/etc/apache2/sites-enabled/mas-preflight.conf")  # the sample is gone


def test_arch_apache_gets_its_site_folder_and_the_proxy_modules(env):  # noqa: F811
    """Arch reads sites from /etc/httpd/conf/conf.d and ships mod_proxy commented out (checked on a real Arch)."""
    from mas.host import CommandResult
    host = env["host"]
    host.makedirs("/etc/httpd/conf/conf.d")
    for module in ("proxy", "proxy_http", "proxy_wstunnel", "headers", "ssl"):
        host.write_text(f"/etc/httpd/modules/mod_{module}.so", "")
    real_run = host.run

    def run(argv, **kw):
        if argv == ["httpd", "-M"]:
            return CommandResult(0, "Loaded Modules:\n core_module (static)\n headers_module (shared)\n", "")
        if argv[0] == "apachectl":
            return CommandResult(0, "Syntax OK", "")
        return real_run(argv, **kw)
    host.run = run
    front = Front(host, env["db"])
    assert front._apache_dir() == "/etc/httpd/conf/conf.d"
    front.prepare("apache", 8088)
    loaded = host.read_text("/etc/httpd/conf/conf.d/00-mas-modules.conf")
    assert "LoadModule proxy_module /etc/httpd/modules/mod_proxy.so" in loaded
    assert "proxy_wstunnel_module" in loaded and "headers_module" not in loaded  # already loaded: not twice


def test_alpine_apache_without_a2enmod_nor_apachectl(env):  # noqa: F811
    """Alpine: sites in /etc/apache2/conf.d, only `httpd` (checked on a real Alpine)."""
    from mas.host import CommandResult
    host = env["host"]
    host.makedirs("/etc/apache2/conf.d")
    host.write_text("/etc/apache2/httpd.conf", "IncludeOptional /etc/apache2/conf.d/*.conf\n")
    calls = []
    real_run = host.run

    def run(argv, **kw):
        calls.append(argv)
        if argv[0] in ("a2enmod", "apachectl", "apache2ctl"):
            return None  # not installed
        if argv == ["httpd", "-M"]:
            return CommandResult(0, "".join(f" {m}_module (shared)\n" for m in Front.APACHE_MODULES), "")
        if argv == ["httpd", "-t"]:
            return CommandResult(1, "", "Invalid command 'ProxyPass'")
        return real_run(argv, **kw)
    host.run = run
    front = Front(host, env["db"])
    assert front._apache_dir() == "/etc/apache2/conf.d"
    with pytest.raises(FrontError, match="apk add apache2-proxy"):
        front.prepare("apache", 8088)
    assert ["httpd", "-t"] in calls and not host.exists("/etc/apache2/conf.d/00-mas-modules.conf")


ROCKY_NGINX = """user nginx;
events {
    worker_connections 1024;
}
http {
    include /etc/nginx/conf.d/*.conf;

    server {
        listen       80;
        listen       [::]:80;
        server_name  _;
        root         /usr/share/nginx/html;

        # Load configuration files for the default server block.
        include /etc/nginx/default.d/*.conf;

        error_page 404 /404.html;
        location = /404.html {
        }

        error_page 500 502 503 504 /50x.html;
        location = /50x.html {
        }
    }
}
"""


def test_the_welcome_site_inside_nginx_conf_is_commented_out(env):  # noqa: F811
    from mas.front import NGINX_CONF, disable_stock, stock_main, stock_sites
    host = env["host"]
    host.write_text(NGINX_CONF, ROCKY_NGINX)
    assert stock_main(host) and NGINX_CONF in stock_sites(host)
    assert "commented out" in disable_stock(host, NGINX_CONF)
    text = host.read_text(NGINX_CONF)
    assert "\n#    server {" in text and "include /etc/nginx/conf.d/*.conf;" in text and text.rstrip().endswith("}")
    assert host.glob(f"{NGINX_CONF}.mas-bak-*")
    # a server of someone's own in nginx.conf: left alone (and still blocks the switch)
    host.write_text(NGINX_CONF, ROCKY_NGINX.replace("server_name  _;", "server_name  shop.example.com;"))
    assert not stock_main(host)


def test_front_sites_send_hsts_unless_the_app_does():
    from mas.front import apache_site, caddy_site
    assert 'header ?Strict-Transport-Security "max-age=31536000"' in caddy_site(["a.test"], 8080)
    https = apache_site(["a.test"], 8080, "/etc/letsencrypt/live/a.test")
    # not "always": that table does not see the app's own header, which would then be sent twice
    assert 'Header setifempty Strict-Transport-Security "max-age=31536000"' in https.split("*:443")[1]
    assert "Strict-Transport" not in apache_site(["a.test"], 8080, None)  # HTTP only until a certificate exists
