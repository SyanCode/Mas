"""Allowed actions on detected services (strict allow-list).

Every ``(manager, action)`` pair maps to one precise command built as an
argument list. Identifiers (unit, app, container, user) come from the scan,
never from the request, and are validated again before use.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from mas.collectors.pm2 import pm2_command
from mas.collectors.processes import load_users
from mas.host import Host
from mas.models import Manager, Service

ACTIONS = ("start", "stop", "restart", "reload", "enable", "disable")
CONFIRM_ACTIONS = {"stop", "restart", "disable"}  # the UI and CLI ask before these

ALLOWED: dict[Manager, tuple[str, ...]] = {
    # enable / disable: started at boot or not (systemctl enable|disable, the service keeps running).
    Manager.SYSTEMD: ("start", "stop", "restart", "reload", "enable", "disable"),
    # enable / disable: in the default runlevel or not (rc-update add|del).
    Manager.OPENRC: ("start", "stop", "restart", "reload", "enable", "disable"),
    # enable / disable: started at boot or not (update-rc.d).
    Manager.SYSVINIT: ("start", "stop", "restart", "reload", "enable", "disable"),
    # enable / disable: linked in /var/service or not (disable stops it as well: runit runs what is linked).
    Manager.RUNIT: ("start", "stop", "restart", "reload", "enable", "disable"),
    # enable / disable: linked in /etc/dinit.d/boot.d or not (enable starts it as well).
    Manager.DINIT: ("start", "stop", "restart", "reload", "enable", "disable"),
    Manager.PM2: ("start", "stop", "restart", "reload"),
    # enable / disable: started again with Docker (restart policy unless-stopped) or never (no)
    Manager.DOCKER: ("start", "stop", "restart", "enable", "disable"),
    Manager.PHP_FPM: ("reload", "restart"),
    Manager.NGINX_STATIC: ("reload",),
    Manager.APACHE: ("reload",),  # the whole web server: only a reload, after its configuration test
    Manager.CADDY: ("reload",),
}

# The configuration test run before reloading Apache or Caddy (nothing is reloaded if it fails).
CONFIG_TESTS = {Manager.APACHE: (["apachectl", "configtest"], ["apache2ctl", "configtest"]),
                Manager.CADDY: (["caddy", "validate", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"],)}

UNIT_RE = re.compile(r"^[A-Za-z0-9@._:-]+\.service$")
PM2_NAME_RE = re.compile(r"^[A-Za-z0-9._@-]+$")
RC_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._:+-]*$")
CONTAINER_RE = re.compile(r"^[0-9a-f]{12,64}$")
ACTION_TIMEOUT = 90.0


class ActionError(Exception):
    pass


@dataclass
class ActionResult:
    ok: bool
    action: str
    service_id: str | None
    command: list[str] = field(default_factory=list)
    output: str = ""

    def as_dict(self) -> dict:
        return {"ok": self.ok, "action": self.action, "service_id": self.service_id,
                "command": self.command, "output": self.output}


def available_actions(svc: Service) -> list[str]:
    allowed = ALLOWED.get(svc.manager, ())
    if svc.manager == Manager.PHP_FPM and not svc.unit:
        return []
    if svc.manager in (Manager.SYSTEMD, Manager.OPENRC, Manager.SYSVINIT, Manager.RUNIT, Manager.DINIT, Manager.PM2, Manager.DOCKER) and not (svc.unit or svc.container_id):
        return []
    return list(allowed)


def _check(regex: re.Pattern, value: str | None, what: str) -> str:
    if not value or not regex.fullmatch(value):
        raise ActionError(f"refusing to act on invalid {what}: {value!r}")
    return value


def nginx_reload(host: Host) -> ActionResult:
    """``nginx -t`` first; reload only if the configuration is valid."""
    test = host.run(["nginx", "-t"], timeout=ACTION_TIMEOUT)
    if test is None:
        return ActionResult(False, "nginx-reload", None, ["nginx", "-t"], "nginx binary not found")
    test_output = (test.stderr + test.stdout).strip()
    if not test.ok:
        return ActionResult(False, "nginx-reload", None, ["nginx", "-t"],
                            f"configuration test failed, nginx NOT reloaded:\n{test_output}")
    argv = ["systemctl", "reload", "nginx"]
    res = host.run(argv, timeout=ACTION_TIMEOUT)
    if res is None:
        return ActionResult(False, "nginx-reload", None, argv, "systemctl not found")
    return ActionResult(res.ok, "nginx-reload", None, argv,
                        "\n".join(x for x in (test_output, res.stdout.strip(), res.stderr.strip()) if x))


def _command(host: Host, svc: Service, action: str) -> list[str]:
    if svc.manager in (Manager.SYSTEMD, Manager.PHP_FPM):
        return ["systemctl", action, _check(UNIT_RE, svc.unit, "systemd unit")]
    if svc.manager == Manager.OPENRC:
        name = _check(RC_NAME_RE, svc.unit, "OpenRC service")
        if action in ("enable", "disable"):
            return ["rc-update", "add" if action == "enable" else "del", name, "default"]
        return ["rc-service", name, action]
    if svc.manager in (Manager.SYSVINIT, Manager.RUNIT, Manager.DINIT):
        # as systemctl: Host.run makes it service / update-rc.d or sv / links (mas.platform)
        return ["systemctl", action, _check(RC_NAME_RE, svc.unit, f"{svc.manager.value} service") + ".service"]
    if svc.manager == Manager.PM2:
        name = _check(PM2_NAME_RE, svc.unit, "pm2 app name")
        user = next((u for u in load_users(host).values() if u.name == svc.user), None)
        if user is None:
            raise ActionError(f"unknown pm2 owner {svc.user!r}")
        argv = pm2_command(host, user, [action, name])
        if argv is None:
            raise ActionError("pm2 binary not found or insufficient privileges")
        return argv
    raise ActionError(f"no command for {svc.manager.value}")


def run_action(host: Host, svc: Service, action: str) -> ActionResult:
    if action not in available_actions(svc):
        raise ActionError(f"action {action!r} is not allowed for {svc.manager.value} service {svc.id}")

    if svc.manager == Manager.NGINX_STATIC:
        result = nginx_reload(host)
        result.service_id = svc.id
        return result

    if svc.manager in CONFIG_TESTS:
        unit = _check(UNIT_RE, svc.unit, "systemd unit")
        test = next((r for r in (host.run(argv, timeout=ACTION_TIMEOUT) for argv in CONFIG_TESTS[svc.manager])
                     if r is not None), None)
        if test is None or not test.ok:
            detail = (test.stderr + test.stdout).strip() if test else "configuration test tool not found"
            return ActionResult(False, action, svc.id, CONFIG_TESTS[svc.manager][0],
                                f"configuration test failed, NOT reloaded:\n{detail}")
        argv = ["systemctl", "reload", unit]
        res = host.run(argv, timeout=ACTION_TIMEOUT)
        if res is None:
            return ActionResult(False, action, svc.id, argv, "systemctl not found")
        return ActionResult(res.ok, action, svc.id, argv, (res.stdout + res.stderr).strip())

    if svc.manager == Manager.DOCKER:
        cid = _check(CONTAINER_RE, svc.container_id, "container id")
        body = None
        if action in ("enable", "disable"):  # the container keeps its state; only Docker's restarts change
            api, body = f"/containers/{cid}/update", {
                "RestartPolicy": {"Name": "unless-stopped" if action == "enable" else "no"}}
        else:
            api = f"/containers/{cid}/{action}"
        try:
            host.docker_request("POST", api, body=body)
        except OSError as exc:
            return ActionResult(False, action, svc.id, ["docker-api", "POST", api], str(exc))
        note = "" if body is None else f"restart policy: {body['RestartPolicy']['Name']}"
        return ActionResult(True, action, svc.id, ["docker-api", "POST", api], note)

    argv = _command(host, svc, action)
    res = host.run(argv, timeout=ACTION_TIMEOUT)
    if res is None:
        return ActionResult(False, action, svc.id, argv, f"{argv[0]} not found or timed out")
    output = "\n".join(x for x in (res.stdout.strip(), res.stderr.strip()) if x)
    return ActionResult(res.ok, action, svc.id, argv, output)
