"""Generated nginx sites."""

from __future__ import annotations

from mas import templates


def test_every_site_of_mas_compresses_text_the_same_way_on_every_system():
    for https in (False, True):
        site = templates.vhost("a", "a.example.com", "", https)
        assert site.count("    gzip on;") == 1 and "gzip_vary on;" in site and "gzip_proxied any;" in site
        assert "application/javascript" in site and "image/svg+xml" in site
