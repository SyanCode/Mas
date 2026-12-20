"""Running runit services (Void Linux, Artix), minus the OS ones. Only runs when runit is the init system.

A service runs while its folder is linked in the folder runsvdir watches (/var/service, /run/runit/service on Artix);
runsv writes its state in ``supervise/stat`` and the pid in ``supervise/pid``. Those are read, nothing is executed. For
the apps Mas deploys (templates.RUNIT_UNIT), the run script gives the user, folder and log file.
"""

from __future__ import annotations

import fnmatch
import re

from mas.collectors import ScanContext
from mas.collectors.openrc import OS_SERVICES as OPENRC_OS_SERVICES, OpenRCService

SERVICE_DIRS = ("/var/service", "/run/runit/service")
OS_SERVICES = OPENRC_OS_SERVICES | {
    "agetty-*", "udevd", "dhcpcd*", "sshd", "cronie", "crond", "dcron", "snooze-*", "socklog-*", "nanoklogd",
    "dbus", "chronyd", "ntpd", "openntpd", "wpa_supplicant", "NetworkManager", "acpid", "elogind", "polkitd",
    "runsvdir-*", "sulogin", "uuidd", "statd", "rpcbind", "haveged", "rngd", "iwd", "connmand", "tlp",
}
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._:+-]*$")
# The variables of Mas's own run scripts (templates.RUNIT_UNIT): single-quoted, no shell needed to read them.
_LOG_RE = re.compile(r"^LOG='([^']+)'$", re.M)
_OWNER_RE = re.compile(r"^OWNER='([a-z_][a-z0-9_-]*):[a-z_][a-z0-9_-]*'$", re.M)
_CD_RE = re.compile(r"^cd '([^']+)' \|\| exit 1$", re.M)


def _excluded(ctx: ScanContext, name: str) -> bool:
    return ctx.config.unit_excluded(name) or any(fnmatch.fnmatchcase(name, p) for p in OS_SERVICES)


def collect(ctx: ScanContext) -> list[OpenRCService]:
    if ctx.host.init_system != "runit":
        return []
    base = next((d for d in SERVICE_DIRS if ctx.host.is_dir(d)), None)
    if base is None:
        return []
    out = []
    for path in sorted(ctx.host.glob(f"{base}/*")):
        name = path.rsplit("/", 1)[-1]
        if not _NAME_RE.fullmatch(name) or _excluded(ctx, name):
            continue
        stat = (ctx.host.read_text(f"{path}/supervise/stat", 64) or "").strip()
        if stat.startswith("run"):
            state = "started"
        elif stat.startswith("finish"):
            state = "crashed"  # exited, runsv runs ./finish then starts it again
        else:
            continue  # down: stopped with sv, or runsv not started yet
        text = (ctx.host.read_text(f"{path}/supervise/pid", 64) or "").strip()
        pid = int(text) if text.isdigit() and text not in ("0", "1") and ctx.host.exists(f"/proc/{text}") else None
        script = ctx.host.read_text(f"{path}/run", 65536) or ""
        svc = OpenRCService(name, state, init="runit", main_pid=pid)
        svc.description = "runit service"
        logs = [m.group(1)] if (m := _LOG_RE.search(script)) and m.group(1).startswith("/") else []
        # svlogd (the log/ service of a runit service) keeps the current file in the folder it is given
        logs += [p for p in (f"/var/log/{name}/current", f"/var/log/{name}.log", f"/var/log/{name}/error.log")
                 if ctx.host.is_file(p)]
        svc.log_paths = list(dict.fromkeys(logs))
        svc.user = m.group(1) if (m := _OWNER_RE.search(script)) else None
        svc.working_directory = m.group(1) if (m := _CD_RE.search(script)) else None
        out.append(svc)
    return out
