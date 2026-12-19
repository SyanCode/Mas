"""Health checks that need no server: sockets, addresses."""

from __future__ import annotations

from mas.collectors.ports import ListeningSocket


def test_a_database_or_the_docker_api_open_to_the_internet():
    from mas.health import check_exposed_data
    sockets = [ListeningSocket(5432, "127.0.0.1", "postgres", [1]),  # loopback: fine
               ListeningSocket(3306, "10.0.0.5", "mariadbd", [2]),  # private network: fine
               ListeningSocket(6379, "0.0.0.0", "docker-proxy", [3]),
               ListeningSocket(5432, "::", "postgres", [4]),
               ListeningSocket(2375, "51.15.20.9", "dockerd", [5]),
               ListeningSocket(443, "0.0.0.0", "nginx", [6])]
    checks = {c.title: c for c in check_exposed_data(sockets)}
    assert set(checks) == {"Redis is reachable from the internet", "PostgreSQL is reachable from the internet",
                           "The Docker API is reachable from the internet"}
    redis = checks["Redis is reachable from the internet"]
    assert redis.level == "error" and "ufw and firewalld do not filter" in redis.detail
    assert '"127.0.0.1:6379:6379"' in redis.fix
    assert checks["PostgreSQL is reachable from the internet"].level == "warning"
    assert "as root" in checks["The Docker API is reachable from the internet"].detail
    assert check_exposed_data([ListeningSocket(5432, "fd00::5", "postgres", [1])]) == []


def test_a_wildcard_certificate_is_never_offered_for_deletion(tmp_path):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from mas.health import Lineage, check_certificates
    from mas.host import FixtureHost
    host = FixtureHost(tmp_path / "root")
    host.symlinks.add("cert.pem")
    later = datetime.now(timezone.utc) + timedelta(days=80)
    for name in ("mas-wildcard-example.com", "wild.other.org"):
        host.write_text(f"/etc/letsencrypt/live/{name}/cert.pem", "x")
    mine = Lineage("mas-wildcard-example.com", {}, ["*.example.com", "example.com"], later)
    other = Lineage("wild.other.org", {}, ["*.other.org"], later)
    # nothing served yet: the wildcard of Mas is kept, any other one is "not used"
    titles = [c.title for c in check_certificates(host, [], [mine, other]) if "renewal" not in c.title]
    assert titles == ["wild.other.org: not used by any enabled site"]
    # a site under the wildcard counts as a use
    site = SimpleNamespace(names=["shop.other.org"], ssl_certificate=None)
    assert [c for c in check_certificates(host, [site], [mine, other]) if "renewal" not in c.title] == []
    deep = SimpleNamespace(names=["a.b.other.org"], ssl_certificate=None)  # two labels down: not covered
    assert [c.title for c in check_certificates(host, [deep], [other]) if "renewal" not in c.title] == ["wild.other.org: not used by any enabled site"]
