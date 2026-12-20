"""Running sysvinit services (Devuan), minus the OS ones. Only runs when sysvinit is the init system.

sysvinit keeps no list of what runs: a service is one of /etc/init.d whose pid file (``/run/<name>.pid``…) names a
live process. Nothing is executed: no ``status`` of every script. The script gives the description, and for the apps
Mas deploys (templates.SYSV_UNIT) the user, folder and log file.
"""

from __future__ import annotations

import fnmatch
import re

from mas.collectors import ScanContext
from mas.collectors.openrc import OS_SERVICES as OPENRC_OS_SERVICES, OpenRCService

OS_SERVICES = OPENRC_OS_SERVICES | {
    "cron", "anacron", "atd", "rsyslog", "ssh", "dropbear", "apache2", "php*-fpm", "unattended-upgrades", "chrony",
    "ntpsec", "ntp", "openntpd", "elogind", "eudev", "procps", "sendsigs", "umount*", "halt", "reboot", "single",
    "rc", "rcS", "rc.local", "bootlogs", "rmnologin", "skeleton", "README", "*.sh", "cgroupfs-mount", "haveged",
    "irqbalance", "exim4", "nscd", "nslcd", "lvm2*", "mdadm*", "cryptdisks*", "kmod", "keyboard-setup*", "x11-common",
}
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._:+-]*$")
_DESCRIPTION_RE = re.compile(r"^#\s*Short-Description:\s*(.+?)\s*$", re.M)
# The variables of Mas's own app scripts (templates.SYSV_UNIT): single-quoted, no shell needed to read them.
_LOG_RE = re.compile(r"^LOG='([^']+)'$", re.M)
_OWNER_RE = re.compile(r"^OWNER='([a-z_][a-z0-9_-]*):[a-z_][a-z0-9_-]*'$", re.M)
_CHDIR_RE = re.compile(r"--chdir '([^']+)'")


def _excluded(ctx: ScanContext, name: str) -> bool:
    return ctx.config.unit_excluded(name) or any(fnmatch.fnmatchcase(name, p) for p in OS_SERVICES)


def collect(ctx: ScanContext) -> list[OpenRCService]:
    if ctx.host.init_system != "sysvinit":
        return []
    out = []
    for path in sorted(ctx.host.glob("/etc/init.d/*")):
        name = path.rsplit("/", 1)[-1]
        if not _NAME_RE.fullmatch(name) or ".mas-bak-" in name or ".dpkg-" in name or _excluded(ctx, name):
            continue
        pid = None
        for pidfile in (f"/run/{name}.pid", f"/var/run/{name}.pid", f"/run/{name}/{name}.pid"):
            text = (ctx.host.read_text(pidfile, 64, follow=False) or "").strip()
            if text.isdigit() and text not in ("0", "1") and ctx.host.exists(f"/proc/{text}"):
                pid = int(text)
                break
        if pid is None:
            continue  # stopped, or a service that keeps no pid file: its processes still show by their ports
        script = ctx.host.read_text(path, 65536) or ""
        svc = OpenRCService(name, "started", init="sysvinit", main_pid=pid)
        m = _DESCRIPTION_RE.search(script)
        svc.description = m.group(1) if m else ""
        logs = [m.group(1)] if (m := _LOG_RE.search(script)) and m.group(1).startswith("/") else []
        logs += [p for p in (f"/var/log/{name}.log", f"/var/log/{name}/{name}.log", f"/var/log/{name}/error.log")
                 if ctx.host.is_file(p)]
        svc.log_paths = list(dict.fromkeys(logs))
        svc.user = m.group(1) if (m := _OWNER_RE.search(script)) else None
        svc.working_directory = m.group(1) if (m := _CHDIR_RE.search(script)) else None
        out.append(svc)
    return out
