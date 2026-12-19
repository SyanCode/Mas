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
