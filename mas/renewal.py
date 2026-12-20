"""Certificates renewed on every system, and served as soon as they are renewed.

What the distributions ship differs: Debian and Ubuntu run ``certbot.timer``; Fedora, RHEL and Arch ship
``certbot-renew.timer`` but leave it off; openSUSE and Alpine ship nothing at all. Mas turns on the timer the
distribution has, and where there is none it runs ``certbot renew`` itself, twice a day (certbot renews only what is
within 30 days of expiry, so a run that has nothing to do changes nothing).

certbot reloads nothing once a renewed certificate is written (its nginx plugin reloads nginx before, for the
challenge): nginx would serve the old certificate until something else reloads it, and a quiet server would reach the
expiry date with the new one on disk. A deploy hook (``HOOK``) reloads nginx, Apache or httpd after every renewal,
with systemd or OpenRC, whoever started certbot.
"""

from __future__ import annotations

import time

from mas.host import Host

RENEWAL_DIR = "/etc/letsencrypt/renewal"
HOOK = "/etc/letsencrypt/renewal-hooks/deploy/50-mas-reload"
HOOK_TEXT = """#!/bin/sh
# Written by Mas (mas.renewal): a renewed certificate is served at once (certbot reloads nothing after a renewal).
for svc in nginx apache2 httpd; do
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
        systemctl is-active --quiet "$svc" && systemctl reload "$svc"
    elif command -v rc-service >/dev/null 2>&1; then
        rc-service --exists "$svc" 2>/dev/null && rc-service "$svc" status >/dev/null 2>&1 && rc-service "$svc" reload
    fi
done
exit 0
"""
TIMERS = ("certbot.timer", "certbot-renew.timer")
UNIT_DIRS = ("/etc/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system")
EVERY = 12 * 3600
LAST = "certrenew:last"      # when Mas last ran certbot renew itself
FAILED = "certrenew:failed"  # why that run failed ("" once one works)


def timer(host: Host) -> str | None:
    """The renewal timer the distribution ships (systemd); None where there is none (OpenRC, openSUSE) or where
    systemd does not run (sysvinit on Devuan, a container: the timer file is there and never fires)."""
    if host.init_system != "systemd":
        return None
    return next((t for t in TIMERS if any(host.exists(f"{d}/{t}") for d in UNIT_DIRS)), None)


def has_certificates(host: Host) -> bool:
    return bool(host.glob(f"{RENEWAL_DIR}/*.conf"))


def ensure(host: Host) -> list[str]:
    """The reload hook in place, and the distribution's timer on. Returns what changed."""
    done: list[str] = []
    if not has_certificates(host):
        return done
    if host.read_text(HOOK) != HOOK_TEXT:
        host.makedirs(HOOK.rsplit("/", 1)[0])
        host.write_text(HOOK, HOOK_TEXT, mode=0o755)
        done.append(f"{HOOK}: nginx (or Apache) reloads after each renewal")
    unit = timer(host)
    if unit:
        # enabled at boot and running now: a package installed after the boot is enabled but not started yet
        state = host.run(["systemctl", "is-enabled", unit])
        active = host.run(["systemctl", "is-active", unit])
        if (state is not None and state.stdout.strip() not in ("enabled", "static", "alias", "enabled-runtime")) or (
                active is not None and active.stdout.strip() != "active"):
            res = host.run(["systemctl", "enable", "--now", unit], timeout=60)
            if res is not None and res.ok:
                done.append(f"{unit} enabled: certbot renews the certificates")
    return done


def renew_argv(host: Host) -> list[str]:
    argv = ["certbot", "renew", "--non-interactive", "--quiet"]
    # Inside mas.service /etc is read-only for certbot's nginx plugin: on systemd it runs as a unit of PID 1.
    if host.run(["systemctl", "is-system-running"]) is not None:  # as for a new certificate (mas.deploy)
        argv = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--unit",
                f"mas-certbot-renew-{int(time.time())}", *argv]
    return argv


def tick(db, host: Host, now: float | None = None) -> dict | None:
    """Called often: the hook and the timer checked, and where no timer exists a renewal run every 12 hours."""
    if not has_certificates(host):
        return None
    ensure(host)
    if timer(host):
        return None
    now = now or time.time()
    try:
        last = float(db.get_setting(LAST) or 0)
    except ValueError:
        last = 0.0
    if now - last < EVERY:
        return None
    db.set_setting(LAST, str(now))
    res = host.run(renew_argv(host), timeout=1800)
    if res is None:
        db.set_setting(FAILED, "certbot is not installed")
        return {"ok": False}
    if not res.ok:
        text = ((res.stderr or "") + (res.stdout or "")).strip()
        detail = text[-300:].split("\n", 1)[-1] if len(text) > 300 else text  # whole lines from the end
        detail = detail or f"exit code {res.returncode}"
        db.set_setting(FAILED, detail)
        db.audit("certificates", "cert-renew", False, detail=detail)
        return {"ok": False, "detail": detail}
    db.set_setting(FAILED, "")
    return {"ok": True}
