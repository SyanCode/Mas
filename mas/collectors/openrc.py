"""Started OpenRC services (Alpine, Gentoo, Artix), minus the OS ones. Only runs when OpenRC is the init system.

``rc-status --servicelist`` gives the services and their state; the init script (``/etc/init.d/<name>``) gives the
command, its user and folder; the pid file (``pidfile=`` of the script, or ``/run/<name>.pid``) the main process.
"""

from __future__ import annotations

import fnmatch
import re
import shlex
from dataclasses import dataclass, field

from mas.collectors import ScanContext

# Services of the OS itself on Alpine / Gentoo: never "sites".
OS_SERVICES = {
    "acpid", "agetty*", "bootmisc", "cgroups", "chronyd", "consolefont", "crond", "devfs", "dmesg", "fsck",
    "hostname", "hwclock", "hwdrivers", "killprocs", "klogd", "keymaps", "local", "localmount", "loopback",
    "machine-id", "mdev", "modules", "mount-ro", "net.*", "netmount", "networking", "ntpd", "osclock", "procfs",
    "root", "savecache", "seedrng", "sshd", "swap", "sysctl", "sysfs", "syslog", "termencoding",
    "udev*", "urandom", "firstboot", "dbus", "elogind", "docker", "containerd", "nginx", "php-fpm*", "mas",
    "fail2ban", "iptables", "ip6tables", "nftables", "ufw", "qemu-guest-agent", "cloud-*", "tiny-cloud*",
}
_LINE_RE = re.compile(r"^\s*([A-Za-z0-9@._:+-]+)\s+\[\s*([a-z ]+?)\s*\]")
_VAR_RE = re.compile(r"""^\s*(command|command_args|command_user|directory|pidfile|description|output_log|error_log)=(.*)$""")


@dataclass
class OpenRCService:
    name: str
    state: str  # started | stopped | crashed | ...
    description: str = ""
    main_pid: int | None = None
    working_directory: str | None = None
    user: str | None = None
    exec_start: str | None = None
    log_paths: list[str] = field(default_factory=list)
    init: str = "openrc"  # or "sysvinit", "runit" or "dinit" (mas.collectors.sysvinit, .runit, .dinit)


def parse_status(output: str) -> list[tuple[str, str]]:
    """(name, state) of ``rc-status --servicelist`` (or any rc-status listing)."""
    out = []
    for line in output.splitlines():
        m = _LINE_RE.match(line)
        if m:
            out.append((m.group(1), m.group(2)))
    return list(dict.fromkeys(out))


def _unquote(value: str) -> str:
    value = value.strip()
    try:
        parts = shlex.split(value, comments=True)
    except ValueError:
        return value.strip("\"'")
    return " ".join(parts)


def parse_init_script(text: str) -> dict[str, str]:
    """The plain ``name=value`` variables of an openrc-run script (no shell is run: ``$`` stays as written)."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = _VAR_RE.match(line)
        if m and m.group(1) not in out:
            out[m.group(1)] = _unquote(m.group(2))
    return out


def _excluded(ctx: ScanContext, name: str) -> bool:
    return ctx.config.unit_excluded(name) or any(fnmatch.fnmatchcase(name, p) for p in OS_SERVICES)


def collect(ctx: ScanContext) -> list[OpenRCService]:
    if ctx.host.init_system != "openrc":
        return []
    res = ctx.host.run(["rc-status", "--servicelist", "--nocolor"])
    if res is None or not res.ok:
        ctx.warn("openrc: rc-status unavailable, OpenRC services not detected")
        return []
    out = []
    for name, state in parse_status(res.stdout):
        if state not in ("started", "crashed") or _excluded(ctx, name):
            continue
        svc = OpenRCService(name, state)
        script = parse_init_script(ctx.host.read_text(f"/etc/init.d/{name}") or "")
        svc.description = script.get("description", "")
        svc.working_directory = script.get("directory") or None
        user = (script.get("command_user") or "").split(":")[0]
        svc.user = user if user and "$" not in user else None
        command = " ".join(x for x in (script.get("command"), script.get("command_args")) if x)
        svc.exec_start = command or None
        logs = [script.get(k) for k in ("output_log", "error_log")]
        logs = [p for p in logs if p and p.startswith("/") and "$" not in p]
        for path in (f"/var/log/{name}.log", f"/var/log/{name}/{name}.log", f"/var/log/{name}/error.log"):
            if ctx.host.is_file(path):
                logs.append(path)
        svc.log_paths = list(dict.fromkeys(logs))
        pidfile = script.get("pidfile")
        candidates = [pidfile] if pidfile and "$" not in pidfile else []
        candidates += [f"/run/{name}.pid", f"/run/{name}/{name}.pid", f"/var/run/{name}.pid"]
        for path in candidates:
            pid = (ctx.host.read_text(path, 64) or "").strip()
            if pid.isdigit() and pid != "0":
                svc.main_pid = int(pid)
                break
        out.append(svc)
    return out
