"""Read the logs of a service, according to its manager. Read-only."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from mas.actions import CONTAINER_RE, PM2_NAME_RE, UNIT_RE
from mas.collectors.pm2 import pm2_command
from mas.collectors.processes import load_users
from mas.host import Host
from mas.models import Manager, Service

MAX_LINES = 2000


@dataclass
class LogSource:
    name: str
    lines: list[str] = field(default_factory=list)
    error: str | None = None

    def as_dict(self) -> dict:
        return {"name": self.name, "lines": self.lines, "error": self.error}


def _journal(host: Host, unit: str | None, lines: int) -> LogSource:
    if not unit or not UNIT_RE.fullmatch(unit):
        return LogSource("journal", error="no systemd unit")
    res = host.run(["journalctl", "-u", unit, "-n", str(lines), "--no-pager", "-o", "short-iso"])
    if res is None or not res.ok:
        return LogSource(f"journalctl -u {unit}", error="journalctl unavailable")
    return LogSource(f"journalctl -u {unit}", res.stdout.splitlines()[-lines:])


def _files(host: Host, paths: list[str], lines: int, owner: int | None = None) -> list[LogSource]:
    out = []
    for path in paths:
        content = host.tail(path, lines, owner=owner)
        out.append(LogSource(path, content or [], None if content is not None else
                             "cannot read file" if owner is None else "cannot read file (not a file of the app's user)"))
    return out


def demux_docker(data: bytes) -> list[str]:
    """Docker multiplexes stdout/stderr with 8-byte frame headers (non-TTY containers)."""
    if len(data) < 8 or data[0] not in (0, 1, 2) or data[1:4] != b"\0\0\0":
        return data.decode("utf-8", "replace").splitlines()
    chunks, pos = [], 0
    while pos + 8 <= len(data):
        (size,) = struct.unpack(">I", data[pos + 4 : pos + 8])
        chunks.append(data[pos + 8 : pos + 8 + size])
        pos += 8 + size
    return b"".join(chunks).decode("utf-8", "replace").splitlines()


def get_logs(host: Host, svc: Service, lines: int = 200) -> list[LogSource]:
    lines = max(1, min(int(lines), MAX_LINES))

    if svc.manager in (Manager.SYSTEMD, Manager.PHP_FPM):
        sources = [_journal(host, svc.unit, lines)]
        if svc.manager == Manager.PHP_FPM:
            sources += _files(host, svc.log_paths, lines)
        return sources

    if svc.manager in (Manager.OPENRC, Manager.SYSVINIT, Manager.RUNIT, Manager.DINIT):
        if svc.log_paths:
            return _files(host, svc.log_paths, lines)
        # No log file of its own: the lines of the system log that name the service (syslog on Devuan).
        system_log = next((p for p in ("/var/log/messages", "/var/log/syslog", "/var/log/daemon.log")
                           if host.is_file(p)), "/var/log/messages")
        content = host.tail(system_log, MAX_LINES * 5) or []
        name = svc.unit or svc.name
        matched = [line for line in content if name in line][-lines:]
        return [LogSource(f"{system_log} ({name})", matched, None if content else "no log file found")]

    if svc.manager == Manager.PM2:
        user = next((u for u in load_users(host).values() if u.name == svc.user), None)
        if svc.log_paths:
            # the paths come from `pm2 jlist`, run as the app's user: only that user's own files are read
            return _files(host, svc.log_paths, lines, owner=user.uid if user else -1)
        if not user or not svc.unit or not PM2_NAME_RE.fullmatch(svc.unit):
            return [LogSource("pm2", error="pm2 app unknown")]
        argv = pm2_command(host, user, ["logs", svc.unit, "--nostream", "--lines", str(lines)])
        res = host.run(argv) if argv else None
        if res is None or not res.ok:
            return [LogSource("pm2 logs", error="pm2 logs unavailable")]
        return [LogSource(f"pm2 logs {svc.unit}", res.stdout.splitlines()[-lines:])]

    if svc.manager == Manager.DOCKER:
        if not svc.container_id or not CONTAINER_RE.fullmatch(svc.container_id):
            return [LogSource("docker", error="no container id")]
        api = f"/containers/{svc.container_id}/logs?stdout=1&stderr=1&timestamps=1&tail={lines}"
        try:
            data = host.docker_request("GET", api)
        except OSError as exc:
            return [LogSource("docker logs", error=str(exc))]
        return [LogSource(f"docker logs {svc.unit or svc.container_id[:12]}", demux_docker(data)[-lines:])]

    if svc.manager in (Manager.NGINX_STATIC, Manager.APACHE, Manager.CADDY):
        return _files(host, svc.log_paths, lines)

    return [LogSource("logs", error="no log source for an unmanaged process")]
