"""What kind of machine Mas runs on, and how to talk to it.

Mas was written for Debian + systemd + nginx + Docker. This module finds what the machine actually has and lets the
rest of Mas keep its simple commands:

- **Distribution** from ``/etc/os-release`` (family: debian, rhel, arch, suse, alpine, other) and its package manager.
- **Init system**: systemd, or OpenRC (Alpine, Gentoo, Artix). On OpenRC, ``systemctl <verb> <unit>`` commands are
  translated to ``rc-service`` / ``rc-update`` by :func:`translate_argv`, which :class:`mas.host.Host` applies to
  every command it runs, so a reload of nginx or a restart of a service works the same.
- **Container engine**: Docker, or Podman through its Docker-compatible socket (``/run/podman/podman.sock``) and
  CLI (``podman`` when there is no ``docker`` binary; ``podman compose`` for compose files).
- **Web servers, firewall, mandatory access control, cgroup version**, for the compatibility report
  (``mas platform``, ``GET /api/platform``) which says, feature by feature, what works on this machine and why not.

Read-only: nothing here changes the system.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import asdict, dataclass, field

DOCKER_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock", "/run/podman/podman.sock",
                  "/var/run/podman/podman.sock")

FAMILIES = {
    "debian": ("debian", "ubuntu", "raspbian", "linuxmint", "pop", "devuan", "kali"),
    "rhel": ("fedora", "rhel", "centos", "rocky", "almalinux", "ol", "amzn", "eurolinux", "circle"),
    "arch": ("arch", "manjaro", "endeavouros", "artix", "garuda"),
    "suse": ("opensuse", "opensuse-leap", "opensuse-tumbleweed", "sles", "suse"),
    "alpine": ("alpine", "postmarketos"),
    "gentoo": ("gentoo",),
    "void": ("void",),
    "chimera": ("chimera",),  # dinit, apk 3, a BSD userland
}
PACKAGE_MANAGERS = {"debian": "apt", "rhel": "dnf", "arch": "pacman", "suse": "zypper", "alpine": "apk",
                    "gentoo": "emerge", "void": "xbps", "chimera": "apk"}

_UNIT_SUFFIX = re.compile(r"\.service$")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9@._:-]+$")


def parse_os_release(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and not key.lstrip().startswith("#"):
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            out[key.strip()] = value
    return out


def family_of(os_release: dict[str, str]) -> str:
    ids = [os_release.get("ID", "").lower()] + os_release.get("ID_LIKE", "").lower().split()
    for candidate in ids:
        for family, members in FAMILIES.items():
            if candidate in members:
                return family
    return "other"


# The init systems Mas drives services and deploys apps on.
SUPPORTED_INITS = ("systemd", "openrc", "sysvinit", "runit", "dinit")


def detect_init(host) -> str:
    """"systemd", "openrc", "sysvinit", "runit", "dinit" or "unknown". systemd wins when both look present (its runtime folder only
    exists when it is PID 1)."""
    if host.is_dir("/run/systemd/system"):
        return "systemd"
    if host.exists("/run/openrc") or host.exists("/sbin/openrc-run") or host.exists("/sbin/openrc"):
        return "openrc"
    comm = (host.read_text("/proc/1/comm") or "").strip()
    if comm == "systemd":
        return "systemd"
    if comm in ("init", "openrc-init") and host.exists("/etc/init.d") and host.exists("/sbin/rc-service"):
        return "openrc"
    # dinit (Artix, Chimera): dinit is PID 1, dinitctl talks to it
    if comm == "dinit":
        return "dinit"
    # runit (Void, Artix): runit is PID 1 and keeps its state in /run/runit
    if comm in ("runit", "runit-init") or (host.is_dir("/run/runit") and host.exists("/usr/bin/sv")):
        return "runit"
    # sysvinit (Devuan, Debian without systemd): init is PID 1, services are /etc/init.d scripts run by `service`
    if comm == "init" and host.is_dir("/etc/init.d") and (host.exists("/usr/sbin/service") or host.exists("/sbin/service")):
        return "sysvinit"
    return "unknown"


def docker_socket(host) -> str | None:
    """The first Docker API socket present: Docker's, or Podman's Docker-compatible one."""
    for path in DOCKER_SOCKETS:
        if host.exists(path):
            return path
    return None


def _rc_name(unit: str) -> str | None:
    name = _UNIT_SUFFIX.sub("", unit)
    return name if _SAFE_NAME.fullmatch(name) and not name.startswith("-") else None


# Options of systemd-run that take their value as the next argument.
_RUN_VALUE_OPTS = {"--unit", "-u", "--property", "-p", "--setenv", "-E", "--description", "--slice", "--uid",
                   "--gid", "--working-directory", "--nice"}


def _without_systemd_run(argv: list[str]) -> list[str]:
    """``systemd-run --wait --pipe [options] cmd…`` on OpenRC: Mas runs without a sandbox there, so the command
    runs as it is (``--setenv`` kept through ``env``). A detached run (``--no-block``) is left as it is: its
    caller starts it in the background itself (mas.webupdate)."""
    env: list[str] = []
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        opt = argv[i]
        if opt == "--no-block":
            return argv
        name, eq, value = opt.partition("=")
        if name in _RUN_VALUE_OPTS and not eq:
            value = argv[i + 1] if i + 1 < len(argv) else ""
            i += 1
        if name in ("--setenv", "-E") and "=" in value:
            env.append(value)
        i += 1
    command = argv[i:]
    if not command:
        return argv
    return (["env", *env] if env else []) + command


def translate_argv(argv: list[str], init: str, which=shutil.which) -> list[str]:
    """The command to run on this machine for ``argv`` written for Debian + systemd + Docker.

    - ``docker …`` becomes ``podman …`` when only Podman is installed (Podman takes the same arguments, including
      ``compose``).
    - Without systemd as PID 1 (OpenRC, sysvinit as on Devuan, runit, a container), ``systemd-run … cmd`` runs ``cmd``
      itself: systemd-run cannot work there, and there is no sandbox of mas.service to leave.
    - On OpenRC, sysvinit and runit, ``systemctl start|stop|restart|reload|status|is-active|enable|disable <unit>…``
      becomes the matching ``rc-service`` / ``rc-update``, ``service`` / ``update-rc.d`` or ``sv`` / link commands
      (_rc), and
      ``systemctl daemon-reload`` a no-op (``true``).
    """
    if not argv:
        return argv
    head = argv[0]
    if head == "docker" and which("docker") is None and which("podman") is not None:
        return ["podman", *argv[1:]]
    if head == "systemd-run" and init != "systemd":
        return _without_systemd_run(argv)
    if head == "systemctl" and init in ("openrc", "sysvinit", "runit", "dinit"):
        return _rc(argv, init)
    return argv


# runit: the folder runsvdir watches ($r), on Void and on Artix (a service is defined in /etc/sv, or /etc/runit/sv
# on Artix: Mas writes its own in /etc/sv everywhere, so the folder is found per service); the wait
# for runsv (a service just linked has no supervise/ok yet, and sv would fail).
RUNIT_DIRS = 'r=/var/service; [ -d "$r" ] || r=/run/runit/service; '

RUNIT_WAIT = ('i=0; while [ ! -e "$r/${s}/supervise/ok" ] && [ "$i" -lt 50 ]; do sleep 0.2; i=$((i + 1)); done; ')

# One service's command on OpenRC and on sysvinit ($s is the service, set by the loop of _rc).
_RC_VERBS = {
    "openrc": {"start": "rc-service $s start", "stop": "rc-service $s stop", "restart": "rc-service $s restart",
               "reload": "rc-service $s reload", "status": "rc-service $s status",
               "is-active": "rc-service $s status", "enable": "rc-update add $s default",
               "disable": "rc-update del $s default"},
    # The init scripts of Debian exit 0 from status only when the service runs (LSB). update-rc.d disable keeps the
    # links (as stop links): defaults alone does nothing once they exist, so enable runs update-rc.d enable as well.
    "sysvinit": {"start": "service $s start", "stop": "service $s stop", "restart": "service $s restart",
                 "reload": "service $s reload", "status": "service $s status",
                 "is-active": "service $s status", "enable": "update-rc.d $s defaults && update-rc.d $s enable",
                 "disable": "update-rc.d $s disable"},
    # runit (Void, Artix): a service runs while its folder is linked in the service folder, which runsvdir
    # watches; sv drives it once runsv has started on it (supervise/ok, a few seconds after the link is made).
    # Enabled means linked, so running: disable stops it as well, enable starts it.
    # sv is given the service's folder: its default one differs between distributions (SVDIR).
    "runit": {**{verb: f"{RUNIT_WAIT}sv {verb} \"$r/${{s}}\"" for verb in ("start", "stop", "restart", "status")},
              "reload": f"{RUNIT_WAIT}sv hup \"$r/${{s}}\"",
              "is-active": "sv status \"$r/${s}\" 2>/dev/null | grep -q '^run:'",
              "enable": "{ d=/etc/sv; [ -d \"$d/${s}\" ] || d=/etc/runit/sv; "
                        "[ -e \"$r/${s}\" ] || ln -s \"$d/${s}\" \"$r/${s}\"; }",
              "disable": "{ sv stop \"$r/${s}\" >/dev/null 2>&1; rm -f \"$r/${s}\"; }"},
    # dinit (Artix, Chimera): dinitctl. A changed service file is read again (reload) before a restart; reload of a
    # service file is not systemd's reload, which sends HUP. enable starts the service and adds it to boot.
    "dinit": {"start": "dinitctl --quiet start $s", "stop": "dinitctl --quiet stop $s",
              "restart": "{ dinitctl --quiet reload $s 2>/dev/null; dinitctl --quiet restart $s 2>/dev/null "
                         "|| dinitctl --quiet start $s; }",
              "reload": "dinitctl --quiet signal HUP $s", "status": "dinitctl status $s",
              # enable and disable refuse a service already in that state: done all the same (its boot link)
              "is-active": "dinitctl is-started $s",
              "enable": "{ dinitctl --quiet enable $s 2>/dev/null || { [ -L /etc/dinit.d/boot.d/$s ] "
                        "&& dinitctl --quiet start $s; }; }",
              "disable": "{ dinitctl --quiet disable $s 2>/dev/null || [ ! -L /etc/dinit.d/boot.d/$s ]; }"},
}


def _rc(argv: list[str], init: str) -> list[str]:
    """``systemctl`` on OpenRC (``rc-service`` / ``rc-update``) and on sysvinit (``service`` / ``update-rc.d``).

    ``enable --now`` starts the service too and ``disable --now`` stops it first, as with systemd; several units are
    taken one after the other. Those run as one ``sh -c`` whose service names are its arguments, never part of the
    script. Anything else is left as is: it fails as it would without systemd, which the caller already handles."""
    args = [a for a in argv[1:] if not a.startswith("-")]
    flags = [a for a in argv[1:] if a.startswith("-")]
    if not args:
        return argv
    verb, units = args[0], args[1:]
    if verb == "daemon-reload":
        return ["true"]
    verbs = _RC_VERBS[init]
    names = [_rc_name(u) for u in units]
    if not names or None in names or verb not in verbs:
        return argv
    script = verbs[verb]
    if init == "openrc" and verb == "is-active" and {"--quiet", "-q"} & set(flags):
        script = "rc-service -q $s status"
    if "--now" in flags and verb == "enable" and init not in ("runit", "dinit"):
        script = f"{script} && {verbs['start']}"
    elif "--now" in flags and verb == "disable" and init != "runit":
        script = f"{verbs['stop']}; {script}"  # stopped even where it was never enabled
    if init == "dinit" and verb == "enable":
        script = verbs["enable"]  # enable starts it: --now changes nothing
    if init == "runit":
        if "--now" in flags and verb == "enable":
            script = f"{verbs['enable']} && {{ {verbs['start']}; }}"
        return ["sh", "-c", f"{RUNIT_DIRS}for s; do {{ {script}; }} || exit 1; done", "sh", *names]
    if len(names) == 1 and "&&" not in script and ";" not in script:
        return [w.replace("$s", names[0]) for w in script.split()]
    script = script.replace("$s", '"$s"')
    return ["sh", "-c", f"for s; do {script} || exit 1; done", "sh", *names]


@dataclass
class Feature:
    key: str
    ok: bool
    detail: str
    fix: str | None = None


@dataclass
class PlatformInfo:
    os_id: str
    os_name: str
    os_version: str
    family: str
    package_manager: str | None
    init: str
    arch: str | None
    container_engine: str | None  # docker | podman | None
    container_socket: str | None
    container_cli: str | None
    web_servers: list[str] = field(default_factory=list)
    firewall: str | None = None  # ufw | firewalld | nftables | iptables | None
    mac: str | None = None  # selinux | apparmor | None
    cgroup: str | None = None  # v2 | v1 | None
    features: list[Feature] = field(default_factory=list)

    def as_dict(self) -> dict:
        out = asdict(self)
        out["supported"] = all(f.ok for f in self.features if f.key in ("init", "nginx"))
        return out


def _binary(host, *names: str) -> str | None:
    for name in names:
        for folder in ("/usr/sbin", "/usr/bin", "/sbin", "/bin", "/usr/local/bin", "/usr/local/sbin"):
            if host.exists(f"{folder}/{name}"):
                return name
    return None


def _container_engine(host, socket: str | None) -> tuple[str | None, str | None]:
    cli = _binary(host, "docker") or _binary(host, "podman")
    if socket and "podman" in socket:
        return "podman", cli
    if socket:
        # A docker.sock served by Podman (podman-docker): the CLI tells.
        return ("podman" if cli == "podman" else "docker"), cli
    if cli == "podman":
        return "podman", cli
    return (("docker" if cli else None), cli)


def _firewall(host) -> str | None:
    if _binary(host, "ufw") and "ENABLED=yes" in (host.read_text("/etc/ufw/ufw.conf") or ""):
        return "ufw"
    if _binary(host, "firewall-cmd") and (host.exists("/run/firewalld/firewalld.pid") or host.exists("/var/run/firewalld")):
        return "firewalld"
    if _binary(host, "nft") and (host.exists("/etc/nftables.conf") or host.exists("/etc/sysconfig/nftables.conf")):
        return "nftables"
    if _binary(host, "iptables"):
        return "iptables"
    return None


def _mac(host) -> str | None:
    enforce = (host.read_text("/sys/fs/selinux/enforce") or "").strip()
    if enforce in ("0", "1"):
        return "selinux" if enforce == "1" else "selinux-permissive"
    if (host.read_text("/sys/module/apparmor/parameters/enabled") or "").strip() == "Y":
        return "apparmor"
    return None


def _cgroup(host) -> str | None:
    if host.exists("/sys/fs/cgroup/cgroup.controllers"):
        return "v2"
    if host.is_dir("/sys/fs/cgroup/memory") or host.is_dir("/sys/fs/cgroup/cpu"):
        return "v1"
    return None


def _web_servers(host) -> list[str]:
    found = []
    if host.exists("/etc/nginx/nginx.conf") or _binary(host, "nginx"):
        found.append("nginx")
    if any(host.exists(p) for p in ("/etc/apache2/apache2.conf", "/etc/httpd/conf/httpd.conf", "/etc/apache2/httpd.conf")):
        found.append("apache")
    if host.exists("/etc/caddy/Caddyfile"):
        found.append("caddy")
    if host.exists("/etc/traefik/traefik.yml") or host.exists("/etc/traefik/traefik.toml") or _binary(host, "traefik"):
        found.append("traefik")
    if host.exists("/etc/haproxy/haproxy.cfg"):
        found.append("haproxy")
    return found


def detect(host) -> PlatformInfo:
    osr = parse_os_release(host.read_text("/etc/os-release") or host.read_text("/usr/lib/os-release") or "")
    family = family_of(osr)
    init = detect_init(host)
    socket = docker_socket(host)
    engine, cli = _container_engine(host, socket)
    uname = host.run(["uname", "-m"], timeout=5)
    web = _web_servers(host)
    info = PlatformInfo(
        os_id=osr.get("ID", "unknown"), os_name=osr.get("PRETTY_NAME") or osr.get("NAME") or "Unknown Linux",
        os_version=osr.get("VERSION_ID", ""), family=family, package_manager=PACKAGE_MANAGERS.get(family),
        init=init, arch=uname.stdout.strip() if uname is not None and uname.ok else None,
        container_engine=engine, container_socket=socket, container_cli=cli, web_servers=web,
        firewall=_firewall(host), mac=_mac(host), cgroup=_cgroup(host),
    )
    info.features = features(info, host)
    return info


def features(info: PlatformInfo, host) -> list[Feature]:
    """What works on this machine, one line per feature, with how to get what is missing."""
    pm = info.package_manager or "the package manager"
    install = {"apt": "apt install", "dnf": "dnf install", "pacman": "pacman -S", "zypper": "zypper install",
               "apk": "apk add", "emerge": "emerge", "xbps": "xbps-install"}.get(info.package_manager or "", f"{pm} install")
    out = [
        Feature("discovery", True, "Sites, ports, processes and containers are read on every Linux system."),
        Feature("init", info.init in SUPPORTED_INITS,
                {"systemd": "systemd: services listed, started, stopped and enabled at boot.",
                 "openrc": "OpenRC: services listed and driven with rc-service / rc-update.",
                 "sysvinit": "sysvinit: services driven with service / update-rc.d.",
                 "runit": "runit: services driven with sv, enabled by their link in /var/service.",
                 "dinit": "dinit: services listed and driven with dinitctl."}.get(
                    info.init, "No supported init system found (systemd, OpenRC, runit, dinit or sysvinit)."),
                None if info.init in SUPPORTED_INITS else "Mas needs systemd, OpenRC, runit, dinit or sysvinit."),
        Feature("deploy", info.init in SUPPORTED_INITS,
                {"systemd": "Apps from GitHub / GitLab run as generated, hardened systemd units.",
                 "openrc": "Apps from GitHub / GitLab run under supervise-daemon (/etc/init.d/mas-app-*), as their "
                           "own user, without systemd's sandbox.",
                 "sysvinit": "Apps from GitHub / GitLab run from /etc/init.d/mas-app-* scripts that start them again "
                             "after a crash, as their own user, without systemd's sandbox or a memory limit.",
                 "runit": "Apps from GitHub / GitLab run as runit services (/etc/sv/mas-app-*) that runsv starts "
                          "again after a crash, as their own user, without systemd's sandbox or a memory limit.",
                 "dinit": "Apps from GitHub / GitLab run as dinit services (/etc/dinit.d/mas-app-*) started again "
                          "after a crash, as their own user, without systemd's sandbox or a memory limit."}.get(
                    info.init, "Deploying apps needs systemd, OpenRC, runit, dinit or sysvinit; discovery and health checks "
                               "work without."),
                None if info.init in SUPPORTED_INITS else "Use a systemd or OpenRC distribution."),
        Feature("nginx", "nginx" in info.web_servers,
                "nginx serves the sites Mas creates." if "nginx" in info.web_servers else "nginx is not installed.",
                None if "nginx" in info.web_servers else f"{install} nginx"),
        Feature("containers", info.container_socket is not None,
                f"{(info.container_engine or 'docker').capitalize()} through {info.container_socket}."
                if info.container_socket else "No Docker or Podman socket: ready-made services and Supabase are off.",
                None if info.container_socket else
                (f"{install} podman && systemctl enable --now podman.socket" if info.family == "rhel"
                 else f"{install} docker.io" if info.family == "debian" else f"{install} docker")),
        Feature("resources", info.cgroup == "v2",
                "Memory and CPU of every service from cgroup v2." if info.cgroup == "v2" else
                "cgroup v1: only Mas apps are measured.",
                None if info.cgroup == "v2" else "Boot with systemd.unified_cgroup_hierarchy=1 (cgroup v2)."),
        Feature("certificates", _binary(host, "certbot") is not None or "caddy" in info.web_servers,
                "Let's Encrypt with certbot." if _binary(host, "certbot") else
                "Caddy gets its own certificates." if "caddy" in info.web_servers else "certbot is not installed.",
                None if _binary(host, "certbot") or "caddy" in info.web_servers else f"{install} certbot"),
    ]
    default_tls = host.read_text("/etc/nginx/conf.d/mas-default-tls.conf") or ""
    if "ssl_reject_handshake" in default_tls:
        quic = "quic reuseport" in default_tls
        out.append(Feature("https", True, ("HTTP/3 (QUIC) next to HTTP/2; " if quic else "")
                           + "HTTPS for an unknown name is refused without showing a certificate."))
    if info.mac == "selinux":
        out.append(Feature("selinux", True, "SELinux enforcing: the installer allows nginx to reach the apps "
                                            "(httpd_can_network_connect) and labels /srv/mas."))
    if info.firewall:
        out.append(Feature("firewall", True, f"Firewall: {info.firewall}. Ports published by ready-made services "
                                             "must be opened there too."))
    others = [w for w in info.web_servers if w in ("traefik", "haproxy")]
    if others:
        out.append(Feature("proxies", True, f"{', '.join(others).capitalize()} detected: their routes are read "
                                            "(domains of the containers and apps behind them)."))
    return out
