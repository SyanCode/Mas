"""Running dinit services (Artix, Chimera Linux), minus the OS ones. Only runs when dinit is the init system.

``dinitctl list`` gives each loaded service, its state and the pid of a running process; services without a process
(internal ones, targets, one-shot scripts) are left out. The service file gives the log file; for the apps Mas
deploys (templates.SUPERVISED_RUN), their run script gives the user, folder and log file.
"""

from __future__ import annotations

import fnmatch
import re

from mas.collectors import ScanContext
from mas.collectors.openrc import OS_SERVICES as OPENRC_OS_SERVICES, OpenRCService

SERVICE_DIRS = ("/etc/dinit.d", "/run/dinit.d", "/usr/local/lib/dinit.d", "/usr/lib/dinit.d", "/lib/dinit.d")
OS_SERVICES = OPENRC_OS_SERVICES | {
    "getty*", "agetty*", "logind", "elogind", "dbus*", "udevd", "network*", "dhcpcd*", "sshd", "cronie", "crond",
    "syslog-ng", "chronyd", "ntpd", "wpa_supplicant", "NetworkManager", "connmand", "iwd", "polkitd", "turnstiled",
    "seatd", "acpid", "rtkit*", "mas",
}
# [{+}     ] name (pid: 123)   /   [{+}     ] name   /   [     {-} ] name (exit status: 1)
_LINE_RE = re.compile(r"^\[(?P<flags>[^\]]*)\]\s+(?P<name>\S+)(?:\s+\(pid:\s*(?P<pid>\d+)\))?")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._:+-]*$")
_LOGFILE_RE = re.compile(r"^\s*logfile\s*=\s*(/\S+)\s*$", re.M)
_COMMAND_RE = re.compile(r"^\s*command\s*=\s*/bin/sh\s+(/etc/mas/dinit/[A-Za-z0-9._-]+\.run)\s*$", re.M)
_LOG_RE = re.compile(r"^LOG='([^']+)'$", re.M)
_OWNER_RE = re.compile(r"^OWNER='([a-z_][a-z0-9_-]*):[a-z_][a-z0-9_-]*'$", re.M)
_CD_RE = re.compile(r"^cd '([^']+)' \|\| exit 1$", re.M)


def parse_list(text: str) -> list[tuple[str, int]]:
    """(name, pid) of the started services that run a process."""
    out = []
    for line in text.splitlines():
        m = _LINE_RE.match(line.strip())
        if m and m.group("pid") and "+" in m.group("flags") and _NAME_RE.fullmatch(m.group("name")):
            out.append((m.group("name"), int(m.group("pid"))))
    return out


def _excluded(ctx: ScanContext, name: str) -> bool:
    return ctx.config.unit_excluded(name) or any(fnmatch.fnmatchcase(name, p) for p in OS_SERVICES)


def collect(ctx: ScanContext) -> list[OpenRCService]:
    if ctx.host.init_system != "dinit":
        return []
    res = ctx.host.run(["dinitctl", "--system", "list"])
    if res is None or not res.ok:
        ctx.warn("dinit: dinitctl list unavailable, dinit services not detected")
        return []
    out = []
    for name, pid in parse_list(res.stdout):
        if _excluded(ctx, name):
            continue
        description = next((t for d in SERVICE_DIRS if (t := ctx.host.read_text(f"{d}/{name}", 65536)) is not None), "")
        svc = OpenRCService(name, "started", init="dinit", main_pid=pid)
        svc.description = "dinit service"
        logs = [m.group(1)] if (m := _LOGFILE_RE.search(description)) else []
        run = m.group(1) if (m := _COMMAND_RE.search(description)) else None
        script = (ctx.host.read_text(run, 65536) or "") if run else ""
        if m := _LOG_RE.search(script):
            logs.insert(0, m.group(1))
        logs += [p for p in (f"/var/log/{name}.log", f"/var/log/dinit/{name}.log") if ctx.host.is_file(p)]
        svc.log_paths = [p for p in dict.fromkeys(logs) if p.startswith("/")]
        svc.user = m.group(1) if (m := _OWNER_RE.search(script)) else None
        svc.working_directory = m.group(1) if (m := _CD_RE.search(script)) else None
        out.append(svc)
    return out
