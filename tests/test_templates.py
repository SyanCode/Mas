"""Generated nginx sites."""

from __future__ import annotations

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
