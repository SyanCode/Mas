"""One-click fixes for the health checks.

The dashboard never sends a command: it names a fix (``cert-delete``…) and its target. Mas runs the
checks again and applies the fix only when that very problem is still reported, with the code below.
What it removes is kept first: a certificate goes to an archive, a renewal file is moved or backed up.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from pathlib import Path

from mas.config import Config
from mas.health import RENEWAL_DIR, SWAP_FILE, meminfo, run_checks, swap_size_mb
from mas.host import Host

# Shown on the button and in the confirmation (English keys, translated by the dashboard).
ACTIONS: dict[str, dict] = {
    "cert-delete": {"label": "Delete the certificate", "danger": True,
                    "confirm": "Mas checks that no configuration uses it, keeps a copy in "
                               "/var/lib/mas/backups/certbot, then runs certbot delete."},
    "cert-retire": {"label": "Retire the renewal file", "danger": False,
                    "confirm": "The renewal file is moved to /root/letsencrypt-retired: certbot stops failing on it."},
    "cert-renew-test": {"label": "Test the renewal", "danger": False,
                        "confirm": "Runs certbot renew --dry-run: nothing changes, the output tells why it fails."},
    "renewal-nginx": {"label": "Renew through nginx", "danger": False,
                      "confirm": "The renewal file is backed up, switched to the nginx method (no more nginx "
                                 "stop), then a test renewal checks it; it is restored if the test fails."},
    "certbot-timer": {"label": "Turn on automatic renewal", "danger": False,
                      "confirm": "Runs systemctl enable --now on the renewal timer of certbot."},
    "logrotate-daily": {"label": "Rotate the logs every day", "danger": False,
                        "confirm": "Starts what runs logrotate every day (logrotate.timer, or crond on OpenRC), now "
                                   "and at boot."},
    "podman-restart": {"label": "Start the services at boot", "danger": False,
                       "confirm": "Mas turns on podman-restart.service and makes it start the containers set to "
                                  "restart unless-stopped as well as always (a drop-in file in "
                                  "/etc/systemd/system/podman-restart.service.d). Nothing is restarted now."},
    "renewal-hook": {"label": "Reload after each renewal", "danger": False,
                     "confirm": "Adds a certbot hook that reloads nginx (or Apache) after each renewal, so the new "
                                "certificate is served at once."},
    "nginx-systemd": {"label": "Restart nginx under systemd", "danger": True,
                      "confirm": "Every site is down for about a second while the stray nginx is stopped and "
                                 "systemd starts it again."},
    "swap-create": {"label": "Create a swap file", "danger": False,
                    "confirm": "Mas creates /swapfile (1 or 2 GB, if the disk keeps 2 GB free), turns it on now and "
                               "at boot (swapfile.swap) and sets vm.swappiness=10: it is only used when the memory "
                               "is full."},
    "protect-links": {"label": "Protect the links", "danger": False,
                      "confirm": "Mas turns on fs.protected_hardlinks and fs.protected_symlinks now and at boot "
                                 "(/etc/sysctl.d/60-mas-protect-links.conf): nobody can link another user's file "
                                 "anymore. Programs that relied on it are rare."},
    "localtime-fix": {"label": "Repair /etc/localtime", "danger": False,
                      "confirm": "Mas removes the folder (only if it is empty, as Docker leaves it) and, when time "
                                 "zones are installed, points /etc/localtime to UTC."},
    "tokens-revoke-idle": {"label": "Revoke these tokens", "danger": True,
                           "confirm": "The API tokens listed are revoked now: whatever still uses one of them loses "
                                      "access. The others are kept."},
    "restore-copies-clean": {"label": "Remove these old copies", "danger": True,
                             "confirm": "The copies listed (data an earlier restore replaced, over 30 days old) are "
                                        "deleted for good. The latest copy of each service and every backup stay."},
    "removed-folders-clean": {"label": "Remove these folders", "danger": True,
                              "confirm": "The folders listed (files of apps and services removed over 30 days ago) "
                                         "are deleted for good. Backups stay."},
    "firewall-open-web": {"label": "Open ports 80 and 443", "danger": False,
                          "confirm": "Mas lets HTTP and HTTPS through the firewall (firewalld: the http and https "
                                     "services of the default zone, kept after a reboot; ufw: allow 80/tcp and "
                                     "443/tcp). Nothing else is opened."},
    "firewall-open-http3": {"label": "Open UDP port 443", "danger": False,
                            "confirm": "Mas lets HTTP/3 through the firewall (firewalld: port 443/udp of the default "
                                       "zone, kept after a reboot; ufw: allow 443/udp). Nothing else is opened."},
    "firewall-open-ports": {"label": "Open its ports", "danger": False,
                            "confirm": "Mas lets the ports this service publishes through the firewall (firewalld: "
                                       "those ports in the zone of the internet-facing interface, kept after a "
                                       "reboot; ufw: allow port/protocol). Only the ports listed are opened."},
    "ssh-root-keys-only": {"label": "Refuse root's password over SSH", "danger": True,
                           "confirm": "Mas writes PermitRootLogin prohibit-password in "
                                      "/etc/ssh/sshd_config.d/00-mas-root.conf and reloads sshd: root signs in with "
                                      "its SSH key only. Open sessions stay open. Check first that the key in "
                                      "/root/.ssh/authorized_keys is yours and on this computer. sshd checks the "
                                      "file first; nothing changes if it refuses it."},
    "disk-cleanup": {"label": "Free disk space", "danger": False,
                     "confirm": "Mas removes what can be made again: system logs older than 30 days (the last 200 MB "
                                "are kept), the package manager's cache, container images no service uses (untagged) "
                                "and the build cache. Sites, databases, uploads, backups and releases are not touched."},
    "updates-auto": {"label": "Install security updates automatically", "danger": False,
                     "confirm": "Debian and Ubuntu: unattended-upgrades is installed and turned on (security updates "
                                "only, every day). Fedora, RHEL and Amazon Linux: dnf-automatic is installed, set to "
                                "apply security updates, and its timer turned on. openSUSE: os-update, security patches "
                                "only. Alpine: apk upgrade every night (the stable branch only gets fixes). The "
                                "server is never restarted by it."},
    "clock-ntp": {"label": "Keep the clock on time", "danger": False,
                  "confirm": "Turns on the time service of the system (timedatectl set-ntp true; on OpenRC, chronyd "
                             "or ntpd added to the default runlevel): it starts now and at every boot."},
    "apps-redeploy": {"label": "Deploy these apps again", "danger": False,
                      "confirm": "Each app is deployed again from its branch, one after the other, as with Deploy: "
                                 "it gets the settings of this version of Mas."},
}
PROTECT_LINKS_SCRIPT = ("printf '# Written by Mas (Health): no link to the files of another user.\\n"
                        "fs.protected_hardlinks = 1\\nfs.protected_symlinks = 1\\n' "
                        "> /etc/sysctl.d/60-mas-protect-links.conf && "
                        "sysctl -q -w fs.protected_hardlinks=1 fs.protected_symlinks=1")
LOCALTIME_SCRIPT = ("rmdir /etc/localtime && if [ -f /usr/share/zoneinfo/UTC ]; then "
                    "ln -s /usr/share/zoneinfo/UTC /etc/localtime; fi")
# Run by systemd (PID 1) through systemd-run: mas.service cannot write /etc nor kernel settings.
PODMAN_RESTART_SCRIPT = """set -e
podman=$(command -v podman)
mkdir -p "$(dirname @@DROPIN@@)"
printf '[Service]\nExecStart=\nExecStart=%s start --all --filter restart-policy=always --filter restart-policy=unless-stopped\n' "$podman" > @@DROPIN@@
systemctl daemon-reload
systemctl enable podman-restart.service
echo "podman-restart.service: enabled, starts the containers set to restart always or unless-stopped at boot"
"""

SWAP_SCRIPT = """set -e
fail() { swapoff /swapfile 2>/dev/null || true; rm -f /swapfile /etc/systemd/system/swapfile.swap; exit 1; }
trap fail ERR
fallocate -l @@SIZE@@M /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=@@SIZE@@ status=none
chmod 600 /swapfile
mkswap /swapfile >/dev/null
cat > /etc/systemd/system/swapfile.swap <<'UNIT'
# Created by Mas (Health → Create a swap file).
[Unit]
Description=Swap file created by Mas

[Swap]
What=/swapfile

[Install]
WantedBy=swap.target
UNIT
systemctl daemon-reload
systemctl enable --now swapfile.swap
trap - ERR
echo 'vm.swappiness = 10' > /etc/sysctl.d/99-mas-swap.conf
sysctl -q -w vm.swappiness=10 || true
swapon --show
"""
SSH_ROOT_SCRIPT = r"""set -e
f=/etc/ssh/sshd_config.d/00-mas-root.conf
printf '# Written by Mas: root signs in with an SSH key only.\nPermitRootLogin prohibit-password\n' > "$f"
chmod 644 "$f"
if ! sshd -t; then rm -f "$f"; echo "sshd refused the setting: nothing changed"; exit 1; fi
case "$(sshd -T | awk 'tolower($1)=="permitrootlogin" {print $2; exit}')" in
  prohibit-password|without-password) ;;  # (sshd -T prints the older name)
  *) rm -f "$f"; echo "another file of /etc/ssh decides first: nothing changed"; exit 1 ;;
esac
systemctl reload sshd 2>/dev/null || systemctl reload ssh 2>/dev/null || rc-service sshd reload 2>/dev/null \
  || { echo "saved, but sshd could not be reloaded: it applies at its next restart"; exit 0; }
echo "root now signs in with its SSH key only"
"""

DISK_CLEANUP_SCRIPT = r"""set +e
avail() { df -Pk / | awk 'NR==2 {print $4}'; }
before=$(avail)
if command -v journalctl >/dev/null 2>&1 && journalctl --vacuum-time=30d --vacuum-size=200M >/dev/null 2>&1; then
  echo "system logs: the last 30 days kept (200 MB at most)"
fi
if command -v apt-get >/dev/null 2>&1; then apt-get clean && echo "apt: package cache emptied"
elif command -v dnf >/dev/null 2>&1; then dnf clean packages >/dev/null && echo "dnf: package cache emptied"
elif command -v yum >/dev/null 2>&1; then yum clean packages >/dev/null && echo "yum: package cache emptied"
elif command -v zypper >/dev/null 2>&1; then zypper --non-interactive clean >/dev/null && echo "zypper: package cache emptied"
elif command -v pacman >/dev/null 2>&1; then pacman -Sc --noconfirm >/dev/null && echo "pacman: old packages removed from the cache"
elif command -v apk >/dev/null 2>&1; then apk cache clean >/dev/null 2>&1 && echo "apk: package cache emptied"
fi
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  docker image prune -f >/dev/null 2>&1 && docker builder prune -f >/dev/null 2>&1 \
    && echo "docker: untagged images and build cache removed"
  # images no container uses (not even a stopped one) for a week: those of removed services, older versions
  docker image prune -af --filter until=168h >/dev/null 2>&1 && echo "docker: images unused for a week removed"
fi
if command -v podman >/dev/null 2>&1; then
  podman image prune -f >/dev/null 2>&1 && echo "podman: untagged images removed"
  podman image prune -af --filter until=168h >/dev/null 2>&1 && echo "podman: images unused for a week removed"
fi
after=$(avail)
echo "freed on /: $(( (after - before) / 1024 )) MB"
"""

AUTO_UPDATES_SCRIPTS = {
    "debian": """set -e
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq unattended-upgrades >/dev/null
printf 'APT::Periodic::Update-Package-Lists "1";\\nAPT::Periodic::Unattended-Upgrade "1";\\n' > /etc/apt/apt.conf.d/20auto-upgrades
if [ ! -d /run/systemd/system ]; then  # sysvinit (Devuan): cron runs the daily apt job, not a systemd timer
    apt-get install -y -qq cron >/dev/null
    update-rc.d cron defaults >/dev/null 2>&1 || true
    service cron start >/dev/null 2>&1 || true
fi
apt-config dump APT::Periodic::Unattended-Upgrade
""",
    "rhel": """set -e
if command -v dnf5 >/dev/null; then
    dnf install -y -q dnf5-plugin-automatic
    conf=/etc/dnf/dnf5-plugins/automatic.conf timer=dnf5-automatic.timer
    mkdir -p /etc/dnf/dnf5-plugins
else
    dnf install -y -q dnf-automatic
    conf=/etc/dnf/automatic.conf timer=dnf-automatic.timer
fi
touch "$conf"
grep -q '^\\[commands\\]' "$conf" || printf '[commands]\\n' >> "$conf"
sed -i -e '/^[[:space:]]*apply_updates[[:space:]]*=/d' -e '/^[[:space:]]*upgrade_type[[:space:]]*=/d' "$conf"
sed -i 's/^\\[commands\\]$/[commands]\\nupgrade_type = security\\napply_updates = yes/' "$conf"
systemctl enable --now "$timer"
echo "$timer: $(systemctl is-enabled "$timer")"
""",
    # openSUSE: os-update, security patches only, never a restart of its own (the Health page says when one is due)
    "suse": """set -e
zypper --non-interactive --quiet install -y os-update >/dev/null
touch /etc/os-update.conf
sed -i -e '/^UPDATE_CMD=/d' -e '/^REBOOT_CMD=/d' /etc/os-update.conf
cmd=security; grep -qi tumbleweed /etc/os-release && cmd=auto  # Tumbleweed has no patches: it updates as a whole
printf 'UPDATE_CMD=%s\\nREBOOT_CMD=none\\n' "$cmd" >> /etc/os-update.conf
systemctl enable --now os-update.timer
echo "os-update.timer: $(systemctl is-enabled os-update.timer)"
""",
    # Alpine: the stable branch only gets fixes; crond's daily folder upgrades every night
    "alpine": """set -e
[ -e /etc/init.d/crond ] || apk add --quiet --no-progress busybox-openrc
cat > /etc/periodic/daily/mas-apk-upgrade <<'SH'
#!/bin/sh
# Written by Mas: the fixes of this Alpine branch, every night (the Health page says when a restart is due).
apk update --quiet && apk upgrade --quiet --no-progress
SH
chmod 755 /etc/periodic/daily/mas-apk-upgrade
rc-update add crond default >/dev/null
rc-service crond status >/dev/null 2>&1 || rc-service crond start
echo "apk upgrade runs every night"
""",
}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._*-]{0,252}$")
RETIRED_DIR = "/root/letsencrypt-retired"
# Folders searched for programs that still use a certificate (docker compose files, other servers…).
SEARCH_DIRS = ("/etc", "/opt", "/srv")
DISABLED_VHOSTS = "/etc/nginx/sites-available/"  # Debian; elsewhere a disabled site is a *.conf.disabled file


class FixError(Exception):
    pass


def tail(text: str, size: int = 3000) -> str:
    return text.strip()[-size:]


class HealthFixer:
    def __init__(self, host: Host, config: Config, backups_dir: Path,
                 redeploy: Callable[[list[str]], str] | None = None, db=None) -> None:
        self.host, self.config, self.db = host, config, db
        self.redeploy = redeploy  # deploys apps again (the API queues them, the CLI runs them)
        self.backups = backups_dir / "certbot"

    def apply(self, action: str, target: str) -> dict:
        """{ok, output}; FixError when the fix does not apply (anymore)."""
        if action not in ACTIONS or not NAME_RE.fullmatch(target or ""):
            raise FixError("unknown fix")
        if action == "tokens-revoke-idle":  # a check on the database, not on the server
            return self._tokens_revoke_idle(target)
        if action == "podman-restart":  # depends on the database (are there services?): checked on its own
            from mas.health import check_podman_restart
            current = check_podman_restart(self.host, self.db) if self.db is not None else []
        elif action == "firewall-open-ports":  # the services' ports come from the database
            from mas.health import check_stack_firewall
            current = check_stack_firewall(self.host, self.db) if self.db is not None else []
        else:
            current = run_checks(self.host, self.config, dns=False)
        if not any(c.action == action and c.target == target for c in current):
            raise FixError("this problem is not reported anymore: check again")
        return getattr(self, "_" + action.replace("-", "_"))(target)

    # -- this server ------------------------------------------------------------------

    def _protect_links(self, target: str) -> dict:
        # through systemd-run: mas.service cannot write /etc (elsewhere, run as is)
        ok, out = self._run(["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "sh", "-c",
                             PROTECT_LINKS_SCRIPT])
        return {"ok": ok, "output": out or ("links are protected" if ok else "failed")}

    def _localtime_fix(self, target: str) -> dict:
        if not self.host.is_dir("/etc/localtime"):
            raise FixError("/etc/localtime is not a folder anymore")
        if self.host.listdir("/etc/localtime"):
            raise FixError("/etc/localtime holds files: look at them before removing it")
        # through systemd-run: mas.service cannot write /etc (on OpenRC, run as is)
        ok, out = self._run(["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "sh", "-c", LOCALTIME_SCRIPT])
        return {"ok": ok, "output": out or ("/etc/localtime repaired" if ok else "failed")}

    def _firewall_open_web(self, target: str) -> dict:
        if target == "firewalld":
            from mas.health import firewalld_zone
            zone = firewalld_zone(self.host)
            steps = [["firewall-cmd", "--permanent", *([f"--zone={zone}"] if zone else []),
                      "--add-service=http", "--add-service=https"],
                     ["firewall-cmd", "--reload"]]
        elif target == "ufw":  # ufw writes /etc/ufw, which mas.service cannot: through systemd-run
            steps = [["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "ufw", "allow", port]
                     for port in ("80/tcp", "443/tcp")]
        elif target == "iptables":
            return self._iptables_open([(80, "tcp"), (443, "tcp")])
        else:
            raise FixError("unknown firewall")
        outputs = []
        for argv in steps:
            ok, out = self._run(argv, timeout=60)
            outputs.append(out)
            if not ok:
                return {"ok": False, "output": "\n".join(outputs)}
        return {"ok": True, "output": "\n".join(o for o in outputs if o) or "ports 80 and 443 are open"}

    def _firewall_open_ports(self, target: str) -> dict:
        from mas.health import firewalld_zone, stack_ports_closed
        found = next((f for f in stack_ports_closed(self.host, self.db) if f[0]["id"] == target), None)
        if found is None:
            raise FixError("this problem is not reported anymore: check again")
        _app, closed, firewall = found
        if firewall == "firewalld":
            zone = firewalld_zone(self.host)
            steps = [["firewall-cmd", "--permanent", *([f"--zone={zone}"] if zone else []),
                      *(f"--add-port={p}/{proto}" for p, proto in closed)],
                     ["firewall-cmd", "--reload"]]
        elif firewall == "ufw":  # ufw writes /etc/ufw, which mas.service cannot: through systemd-run
            steps = [["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "ufw", "allow", f"{p}/{proto}"]
                     for p, proto in closed]
        elif firewall == "iptables":
            return self._iptables_open(closed)
        else:
            raise FixError("unknown firewall")
        outputs = []
        for argv in steps:
            ok, out = self._run(argv, timeout=60)
            outputs.append(out)
            if not ok:
                return {"ok": False, "output": "\n".join(outputs)}
        return {"ok": True, "output": "\n".join(o for o in outputs if o)
                or "open: " + ", ".join(f"{p}/{proto}" for p, proto in closed)}

    def _iptables_open(self, ports: list[tuple[int, str]]) -> dict:
        """An ACCEPT rule per port at the top of INPUT (IPv4, and IPv6 when ip6tables is there), then the rules
        saved where this system reloads them at boot."""
        from mas.platform import _binary
        outputs: list[str] = []
        tools = ["iptables"] + (["ip6tables"] if _binary(self.host, "ip6tables") else [])
        for tool in tools:
            for port, proto in ports:
                check = self.host.run([tool, "-C", "INPUT", "-p", proto, "--dport", str(port), "-j", "ACCEPT"], timeout=30)
                if check is not None and check.ok:
                    continue  # already there
                ok, out = self._run([tool, "-I", "INPUT", "-p", proto, "--dport", str(port), "-j", "ACCEPT"], timeout=30)
                outputs.append(out)
                if not ok:
                    return {"ok": False, "output": "\n".join(o for o in outputs if o) or f"{tool} refused the rule"}
        saved = self._iptables_save()
        opened = ", ".join(f"{p}/{proto}" for p, proto in ports)
        return {"ok": True, "output": "\n".join(o for o in outputs if o) or f"open: {opened}" + (
            f"; saved ({saved})" if saved else "; not saved: this system has no iptables rules file Mas knows "
            "(install iptables-persistent / iptables-services), so they go away at the next reboot")}

    def _iptables_save(self) -> str | None:
        """Keep the rules after a reboot, the way this system reloads them. Through systemd-run: /etc is read-only
        for mas.service. Returns where, or None."""
        from mas.platform import _binary
        wrap = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect"]
        if _binary(self.host, "netfilter-persistent"):  # Debian, Ubuntu: iptables-persistent
            ok, _ = self._run([*wrap, "netfilter-persistent", "save"], timeout=60)
            return "netfilter-persistent" if ok else None
        if self.host.init_system == "openrc" and self.host.exists("/etc/init.d/iptables"):  # Alpine
            ok, _ = self._run(["rc-service", "iptables", "save"], timeout=60)
            if ok and self.host.exists("/etc/init.d/ip6tables"):
                self._run(["rc-service", "ip6tables", "save"], timeout=60)
            return "rc-service iptables save" if ok else None
        for v4, v6 in (("/etc/sysconfig/iptables", "/etc/sysconfig/ip6tables"),  # RHEL: iptables-services
                       ("/etc/iptables/rules.v4", "/etc/iptables/rules.v6")):
            if self.host.exists(v4):
                script = f"iptables-save > {v4}.mas-new && mv {v4}.mas-new {v4}"
                if self.host.exists(v6) and _binary(self.host, "ip6tables-save"):
                    script += f" && ip6tables-save > {v6}.mas-new && mv {v6}.mas-new {v6}"
                ok, _ = self._run([*wrap, "sh", "-c", script], timeout=60)
                return v4 if ok else None
        return None

    def _firewall_open_http3(self, target: str) -> dict:
        if target == "firewalld":
            from mas.health import firewalld_zone
            zone = firewalld_zone(self.host)
            steps = [["firewall-cmd", "--permanent", *([f"--zone={zone}"] if zone else []), "--add-port=443/udp"],
                     ["firewall-cmd", "--reload"]]
        elif target == "ufw":
            steps = [["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "ufw", "allow", "443/udp"]]
        elif target == "iptables":
            return self._iptables_open([(443, "udp")])
        else:
            raise FixError("unknown firewall")
        outputs = []
        for argv in steps:
            ok, out = self._run(argv, timeout=60)
            outputs.append(out)
            if not ok:
                return {"ok": False, "output": "\n".join(outputs)}
        return {"ok": True, "output": "\n".join(o for o in outputs if o) or "UDP port 443 is open"}

    def _updates_auto(self, target: str) -> dict:
        script = AUTO_UPDATES_SCRIPTS.get(target)
        if script is None:
            raise FixError("not available on this system")
        # through systemd-run: mas.service cannot write /etc
        ok, out = self._run(["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "sh", "-c", script], timeout=600)
        return {"ok": ok, "output": tail(out) or ("security updates are now automatic" if ok else "failed")}

    def _ssh_root_keys_only(self, _target: str) -> dict:
        from mas.health import root_has_ssh_key
        if not root_has_ssh_key(self.host):
            raise FixError("root has no SSH key anymore: add yours first, or you could be locked out")
        # through systemd-run: mas.service cannot write /etc (on OpenRC, run as is)
        ok, out = self._run(["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "sh", "-c", SSH_ROOT_SCRIPT],
                            timeout=60)
        return {"ok": ok, "output": tail(out) or ("done" if ok else "failed")}

    def _disk_cleanup(self, _target: str) -> dict:
        # through systemd-run: outside mas.service's sandbox (on OpenRC, run as is)
        ok, out = self._run(["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "sh", "-c", DISK_CLEANUP_SCRIPT],
                            timeout=900)
        return {"ok": ok, "output": tail(out) or ("done" if ok else "failed")}

    def _clock_ntp(self, _target: str) -> dict:
        if self.host.init_system == "openrc":
            from mas.health import openrc_time_service
            running, service = openrc_time_service(self.host)
            if running or service is None:
                raise FixError("this problem is not reported anymore, or a time service must be installed first")
            outputs = []
            for argv in (["rc-update", "add", service, "default"], ["rc-service", service, "start"]):
                ok, out = self._run(argv, timeout=60)
                outputs.append(out)
                if not ok:
                    return {"ok": False, "output": "\n".join(o for o in outputs if o) or "failed"}
            return {"ok": True, "output": f"{service} keeps the clock on time, now and at every boot"}
        ok, out = self._run(["timedatectl", "set-ntp", "true"], timeout=60)
        return {"ok": ok, "output": out or ("the clock is now kept on time" if ok else "failed")}

    def _tokens_revoke_idle(self, _target: str) -> dict:
        from mas.health import idle_tokens
        if self.db is None:
            raise FixError("run: sudo mas token list, then sudo mas token revoke <id>")
        idle = idle_tokens(self.db)
        if not idle:
            raise FixError("this problem is not reported anymore: check again")
        for t in idle:
            self.db.delete_api_token(t["id"])
        return {"ok": True, "output": "Revoked: " + ", ".join(f"{t['name']} (#{t['id']})" for t in idle)}

    def _restore_copies_clean(self, _target: str) -> dict:
        from mas.health import old_restore_copies
        removed = []
        for path in old_restore_copies(self.host, self.config):  # listed again now: only what is still old
            self.host.remove(path)
            removed.append(path)
        if not removed:
            raise FixError("this problem is not reported anymore: check again")
        return {"ok": True, "output": "Removed: " + ", ".join(removed)}

    def _removed_folders_clean(self, _target: str) -> dict:
        from mas.health import old_removed_folders
        removed = []
        for path in old_removed_folders(self.host, self.config):  # listed again now: only what is still old
            self.host.remove(path)
            removed.append(path)
        if not removed:
            raise FixError("this problem is not reported anymore: check again")
        return {"ok": True, "output": "Removed: " + ", ".join(removed)}

    def _apps_redeploy(self, target: str) -> dict:
        from mas.health import openrc_old_env, units_without_sandbox_update
        apps = units_without_sandbox_update(self.host) if target == "systemd-units" else openrc_old_env(self.host)
        if not apps:
            raise FixError("every app is up to date already")
        if self.redeploy is None:
            raise FixError("run: sudo mas deploy --all")
        return {"ok": True, "output": self.redeploy(apps)}

    def _run(self, argv: list[str], timeout: float = 120) -> tuple[bool, str]:
        res = self.host.run(argv, timeout=timeout)
        if res is None:
            return False, f"{argv[0]} is missing or timed out"
        return res.ok, (res.stdout + ("\n" + res.stderr if res.stderr else "")).strip()

    # -- certificates --------------------------------------------------------------

    def references(self, name: str) -> list[str]:
        """Files outside certbot that still name the certificate's folder."""
        _, out = self._run(["grep", "-R", "-l", "-F", "-I", "-s", "--exclude-dir=letsencrypt",
                            "--exclude-dir=node_modules", "--exclude-dir=.git", "-e", f"live/{name}/",
                            *(str(self.host.real(d)) for d in SEARCH_DIRS)], timeout=90)
        files = []
        for line in (line.strip() for line in out.splitlines()):
            if line:
                try:
                    files.append(self.host.virtual(Path(line)))
                except ValueError:
                    files.append(line)
        return files

    def _cert_delete(self, name: str) -> dict:
        refs = self.references(name)
        blocking = [f for f in refs if not f.startswith(DISABLED_VHOSTS) and not f.endswith(".disabled")]
        if blocking:
            raise FixError(f"still used by: {', '.join(blocking[:10])}. Remove it there first.")
        members = [m for m in (f"live/{name}", f"archive/{name}", f"renewal/{name}.conf")
                   if self.host.exists(f"/etc/letsencrypt/{m}")]
        self.backups.mkdir(parents=True, exist_ok=True, mode=0o700)
        archive = self.backups / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"
        ok, out = self._run(["tar", "czf", str(archive), "-C", str(self.host.real("/etc/letsencrypt")), *members])
        if not ok:
            raise FixError(f"could not keep a copy first, nothing deleted: {tail(out, 500)}")
        ok, out = self._run(["certbot", "delete", "--cert-name", name, "--non-interactive"], timeout=120)
        notes = [f"copy kept in {archive}"]
        if refs:
            notes.append(f"disabled vhosts still naming it: {', '.join(refs)}")
        return {"ok": ok, "output": tail(out) + "\n\n" + "\n".join(notes)}

    def _cert_retire(self, name: str) -> dict:
        src = f"{RENEWAL_DIR}/{name}.conf"
        if not self.host.is_file(src):
            raise FixError(f"{src} is already gone")
        self.host.makedirs(RETIRED_DIR, mode=0o700)
        dest = f"{RETIRED_DIR}/{name}.conf.{time.strftime('%Y%m%d-%H%M%S')}"
        self.host.rename(src, dest)
        return {"ok": True, "output": f"{src} moved to {dest}"}

    def _dry_run(self, name: str) -> list[str]:
        """certbot renew --dry-run, against the authority that gave the certificate: --dry-run alone asks the test
        server of Let's Encrypt, which refuses a name another authority (step-ca, ZeroSSL) issues."""
        from mas.health import parse_renewal
        server = parse_renewal(self.host.read_text(f"{RENEWAL_DIR}/{name}.conf") or "").get("server", "")
        other = server.startswith("https://") and "api.letsencrypt.org" not in server and not any(
            c.isspace() for c in server)
        return ["certbot", "renew", "--cert-name", name, "--dry-run", "--non-interactive",
                *(["--server", server] if other else [])]

    def _cert_renew_test(self, name: str) -> dict:
        ok, out = self._run(self._dry_run(name), timeout=300)
        return {"ok": ok, "output": tail(out)}

    def _renewal_nginx(self, name: str) -> dict:
        path = f"{RENEWAL_DIR}/{name}.conf"
        before = self.host.read_text(path)
        if before is None:
            raise FixError(f"{path} is gone")
        backup = self.host.backup(path)
        after = re.sub(r"^authenticator = standalone$", "authenticator = nginx", before, flags=re.M)
        after = re.sub(r"^(pre_hook|post_hook) = .*\n?", "", after, flags=re.M)
        self.host.write_text(path, after, mode=0o644)
        ok, out = self._run(self._dry_run(name), timeout=300)
        if not ok:
            self.host.write_text(path, before, mode=0o644)
            return {"ok": False, "output": f"the test renewal failed, {path} is restored as it was:\n{tail(out)}"}
        return {"ok": True, "output": f"{path} now renews through nginx (backup: {backup})\n\n{tail(out, 1500)}"}

    # -- services ----------------------------------------------------------------------

    def _swap_create(self, _target: str) -> dict:
        if self.host.exists(SWAP_FILE):
            raise FixError(f"{SWAP_FILE} already exists")
        size = swap_size_mb(meminfo(self.host).get("MemTotal", 0))
        ok, out = self._run(["df", "-Pm", "/"])
        try:
            free = int(out.splitlines()[-1].split()[3])
        except (IndexError, ValueError):
            raise FixError(f"cannot read the free disk space: {tail(out, 300)}") from None
        if free < size + 2048:
            raise FixError(f"not enough disk space: {free} MB free, {size + 2048} MB needed "
                           f"({size} MB of swap and 2 GB kept free)")
        script = SWAP_SCRIPT.replace("@@SIZE@@", str(size))
        ok, out = self._run(["systemd-run", "--quiet", "--wait", "--collect", "--pipe", "bash", "-c", script],
                            timeout=900)
        if not ok:
            return {"ok": False, "output": f"nothing was kept:\n{tail(out)}"}
        return {"ok": True, "output": f"{size // 1024} GB of swap on {SWAP_FILE}, used only when the memory is full"
                                      f"\n\n{tail(out, 1500)}"}

    def _logrotate_daily(self, target: str) -> dict:
        if target == "crond":  # OpenRC
            ok, out = self._run(["rc-update", "add", "crond", "default"])
            ok2, out2 = self._run(["rc-service", "crond", "start"])
            return {"ok": ok and ok2, "output": "\n".join(x for x in (out, out2) if x) or "crond started, now and at boot"}
        ok, out = self._run(["systemctl", "enable", "--now", "logrotate.timer"])
        return {"ok": ok, "output": out or "logrotate.timer enabled and started"}

    def _podman_restart(self, _target: str) -> dict:
        from mas.health import PODMAN_RESTART_DROPIN
        script = PODMAN_RESTART_SCRIPT.replace("@@DROPIN@@", PODMAN_RESTART_DROPIN)
        ok, out = self._run(["systemd-run", "--quiet", "--wait", "--collect", "--pipe", "sh", "-c", script], timeout=120)
        return {"ok": ok, "output": tail(out, 1500) or "podman-restart.service starts the services at every boot"}

    def _renewal_hook(self, _target: str) -> dict:
        from mas import renewal
        done = renewal.ensure(self.host)
        return {"ok": self.host.exists(renewal.HOOK), "output": "\n".join(done) or f"{renewal.HOOK} is in place"}

    def _certbot_timer(self, target: str) -> dict:
        from mas.renewal import TIMERS
        unit = target if target in TIMERS else "certbot.timer"
        ok, out = self._run(["systemctl", "enable", "--now", unit])
        return {"ok": ok, "output": out or f"{unit} enabled and started"}

    def _stray_nginx(self) -> list[int]:
        """The host's own nginx run by root and its workers: never an nginx inside a container (another pid
        namespace) nor one an app user runs."""
        proc = self.host.real("/proc")
        try:
            own_ns = os.readlink(proc / "1" / "ns" / "pid")
        except OSError:
            own_ns = None
        try:  # how deep this namespace is: a process in a container has one more pid in NSpid
            own_depth = len(next(line for line in (proc / "self" / "status").read_text().splitlines()
                                 if line.startswith("NSpid:")).split()) - 1
        except (OSError, StopIteration):
            own_depth = 1
        found: dict[int, tuple[int, int]] = {}  # pid: (ppid, uid)
        for entry in proc.iterdir() if proc.is_dir() else []:
            if not entry.name.isdigit():
                continue
            try:
                if (entry / "comm").read_text().strip() != "nginx":
                    continue
                if own_ns is not None and os.readlink(entry / "ns" / "pid") != own_ns:
                    continue
                fields = dict(line.split(":", 1) for line in (entry / "status").read_text().splitlines() if ":" in line)
                if len(fields.get("NSpid", entry.name).split()) > own_depth:
                    continue  # a nested pid namespace: a container's nginx, not the host's
                found[int(entry.name)] = (int(fields["PPid"].strip()), int(fields["Uid"].split()[0]))
            except (OSError, ValueError, KeyError, IndexError):
                continue
        masters = {pid for pid, (_, uid) in found.items() if uid == 0}
        return sorted(masters | {pid for pid, (ppid, _) in found.items() if ppid in masters})

    def _nginx_systemd(self, _target: str) -> dict:
        pids = self._stray_nginx()
        if pids:
            self._run(["kill", "-9", *map(str, pids)])
        time.sleep(1)
        ok, out = self._run(["systemctl", "start", "nginx"])
        return {"ok": ok, "output": out or "nginx started by systemd"}
