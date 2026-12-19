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
