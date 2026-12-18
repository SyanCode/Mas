"""SELinux labels of the files nginx and PHP-FPM touch (Fedora, RHEL, Rocky, Alma; nothing elsewhere).

The installer allows nginx to reach the apps (``httpd_can_network_connect``) and labels ``/srv/mas`` for the web
server (``httpd_sys_content_t``: read-only for nginx and PHP-FPM, which both run as ``httpd_t``). Two places need
more, and a deploy has to keep them right because a file moved in keeps the label of where it came from:

- every release is put back to the labels of its path (``restorecon``), or nginx answers 403 on a file built or
  copied from elsewhere;
- the app's own folder (``.home``: PHP sessions, its variables file) is writable by PHP-FPM
  (``httpd_sys_rw_content_t``), or ``session_start()`` fails. The installer records that rule with ``semanage``;
  where ``semanage`` is missing, ``chcon`` sets it until the next full relabel, and every deploy sets it again.
"""

from __future__ import annotations

from mas.host import Host

RW_TYPE = "httpd_sys_rw_content_t"
HOME_RULE = r"/srv/mas/apps/[^/]+/\.home(/.*)?"  # mirrored in deploy/install.sh


def enabled(host: Host) -> bool:
    """SELinux is on (enforcing or permissive: labels set now still count once it enforces)."""
    return host.read_text("/sys/fs/selinux/enforce") is not None


def relabel(host: Host, *paths: str) -> list[str]:
    """Put the default labels back; returns the problems (empty: done, or nothing to do)."""
    if not enabled(host) or not paths:
        return []
    res = host.run(["restorecon", "-R", *paths], timeout=120)
    if res is None:
        return ["restorecon is not installed (policycoreutils): files may keep a label nginx cannot read"]
    return [] if res.ok else [f"restorecon failed: {(res.stderr or res.stdout).strip()[-300:]}"]


def writable(host: Host, path: str) -> list[str]:
    """Let the web server (PHP-FPM) write under ``path``: the recorded rule, else chcon."""
    if not enabled(host):
        return []
    problems = relabel(host, path)
    check = host.run(["ls", "-dZ", path], timeout=30)
    if check is not None and check.ok and RW_TYPE in check.stdout:
        return problems
    res = host.run(["chcon", "-R", "-t", RW_TYPE, path], timeout=120)
    if res is None or not res.ok:
        problems.append(f"chcon failed on {path}: PHP may not write its sessions there")
    return problems
