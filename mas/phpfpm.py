"""One PHP-FPM pool per PHP app, running as the app's own user.

The server's shared pool (``www``) runs every PHP site as one user (www-data, apache, nginx…): each site could read
the files of the others, and one busy site took every worker. With a pool of its own, an app runs as its user
(its release is then closed to the other apps, mas.deploy), with a few workers started on demand, its sessions in
its own folder, and nginx reaching it through a socket only nginx's group may open.

Where pools live and what the service is called depends on the distribution:

- Debian / Ubuntu: ``/etc/php/8.2/fpm/pool.d``, service ``php8.2-fpm``, binary ``php-fpm8.2``
- Arch: ``/etc/php/php-fpm.d``, ``php-fpm``
- Fedora / RHEL / Rocky / Alma: ``/etc/php-fpm.d``, ``php-fpm``
- openSUSE: ``/etc/php8/fpm/php-fpm.d``, ``php-fpm``
- Alpine: ``/etc/php83/php-fpm.d``, ``php-fpm83`` (OpenRC)
- Remi's PHP (RHEL family): ``/etc/opt/remi/php83/php-fpm.d``, ``php83-php-fpm``

Every change is checked with ``php-fpm -t`` before the reload, and the previous file is put back if it fails.
Without a known layout, apps keep the shared pool (as before). openSUSE ships ``php-fpm.conf`` only as
``php-fpm.conf.default``: Mas puts it in place the first time. A PHP-FPM installed but not running is started
(and enabled at boot), or the app's socket would never appear.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from mas.host import Host

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


class FpmError(Exception):
    pass


@dataclass(frozen=True)
class Layout:
    pool_dir: str
    service: str
    binary: str
    main_conf: str | None = None  # a main configuration shipped as <file>.default (openSUSE)


def _version_key(path: str, part: int) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", PurePosixPath(path).parts[part]))


def layout(host: Host) -> Layout | None:
    debian = [d for d in host.glob("/etc/php/*/fpm/pool.d") if re.fullmatch(r"\d+\.\d+", PurePosixPath(d).parts[3])]
    if debian:
        d = max(debian, key=lambda p: _version_key(p, 3))
        version = PurePosixPath(d).parts[3]
        return Layout(d, f"php{version}-fpm", f"php-fpm{version}")
    if host.is_dir("/etc/php/php-fpm.d"):  # Arch
        return Layout("/etc/php/php-fpm.d", "php-fpm", "php-fpm")
    if host.is_dir("/etc/php-fpm.d"):  # Fedora, RHEL
        return Layout("/etc/php-fpm.d", "php-fpm", "php-fpm")
    suse = sorted(host.glob("/etc/php*/fpm/php-fpm.d"), key=lambda p: _version_key(p, 2))
    if suse:
        return Layout(suse[-1], "php-fpm", "php-fpm", str(PurePosixPath(suse[-1]).parent / "php-fpm.conf"))
    alpine = [d for d in host.glob("/etc/php*/php-fpm.d") if re.fullmatch(r"php\d+", PurePosixPath(d).parts[2])]
    if alpine:
        d = max(alpine, key=lambda p: _version_key(p, 2))
        suffix = PurePosixPath(d).parts[2][len("php"):]
        return Layout(d, f"php-fpm{suffix}", f"php-fpm{suffix}")
    remi = [d for d in host.glob("/etc/opt/remi/php*/php-fpm.d") if re.fullmatch(r"php\d+", PurePosixPath(d).parts[4])]
    if remi:  # Remi's PHP on RHEL / Rocky / Alma, beside (or instead of) the system's
        d = max(remi, key=lambda p: _version_key(p, 4))
        name = PurePosixPath(d).parts[4]
        return Layout(d, f"{name}-php-fpm", f"/opt/remi/{name}/root/usr/sbin/php-fpm")
    return None


def socket_path(app_id: str) -> str:
    return f"/run/mas-php-{app_id}.sock"


def pool_file(lay: Layout, app_id: str) -> str:
    return f"{lay.pool_dir}/mas-{app_id}.conf"


def php_string(value: str) -> str:
    """A PHP single-quoted string: nothing inside is interpreted but \\ and \\'."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def env_script(env: dict[str, str]) -> str:
    """Loaded before every request of the app (auto_prepend_file): its variables, as getenv(), $_ENV and $_SERVER
    see them with systemd's EnvironmentFile. Kept out of the pool file, which every user can read and where
    PHP-FPM would expand ${...}."""
    pairs = "".join(f"    {php_string(k)} => {php_string(v)},\n" for k, v in sorted(env.items()))
    return ("<?php\n// Written by Mas: the app's variables. Changes are overwritten on the next deploy.\n"
            f"foreach ([\n{pairs}] as $mas_k => $mas_v) {{\n"
            "    putenv($mas_k . '=' . $mas_v);\n"
            "    $_ENV[$mas_k] = $mas_v;\n"
            "    $_SERVER[$mas_k] = $mas_v;\n"
            "}\n"
            "unset($mas_k, $mas_v);\n")


def pool_conf(app_id: str, user: str, web_user: str, web_group: str, sessions: str, max_children: int = 5,
              env_file: str | None = None, base: str | None = None, tmp: str | None = None) -> str:
    # The socket is open to nginx's user, which on many servers is also the user of the shared PHP pool and of
    # other sites: code running as that user could send this pool a script of its own (/tmp/x.php) and run it as
    # the app, with its variables. The pool only reads and runs files under the app's own folder (open_basedir
    # covers the script itself), only .php ones, and keeps its temporary files there too.
    confined = (f"php_admin_value[open_basedir] = {base}/:/usr/share/php/:/usr/share/pear/\n"
                f"php_admin_value[sys_temp_dir] = {tmp}\n"
                f"php_admin_value[upload_tmp_dir] = {tmp}\n" if base and tmp else "")
    return (f"; Written by Mas for app {app_id}. Changes are overwritten on the next deploy.\n"
            f"[mas-{app_id}]\n"
            f"user = {user}\n"
            f"group = {user}\n"
            f"listen = {socket_path(app_id)}\n"
            f"listen.owner = {web_user}\n"
            f"listen.group = {web_group}\n"
            "listen.mode = 0660\n"
            "pm = ondemand\n"
            f"pm.max_children = {max_children}\n"
            "pm.process_idle_timeout = 30s\n"
            "pm.max_requests = 500\n"
            "chdir = /\n"
            "catch_workers_output = yes\n"
            f"php_value[session.save_path] = {sessions}\n"
            "security.limit_extensions = .php\n"
            "php_admin_flag[allow_url_include] = off\n"
            "php_admin_flag[expose_php] = off\n"
            + confined
            + (f"php_admin_value[auto_prepend_file] = {env_file}\n" if env_file else ""))


def has_pool(host: Host, app_id: str) -> bool:
    lay = layout(host)
    return bool(lay and ID_RE.fullmatch(app_id) and host.exists(pool_file(lay, app_id)))


def _main_conf(host: Host, lay: Layout) -> None:
    if lay.main_conf and not host.exists(lay.main_conf) and host.exists(lay.main_conf + ".default"):
        host.write_text(lay.main_conf, host.read_text(lay.main_conf + ".default") or "", mode=0o644)


def _test_and_reload(host: Host, lay: Layout) -> tuple[bool, str]:
    _main_conf(host, lay)
    res = host.run([lay.binary, "-t"], timeout=60)
    if res is not None and not res.ok:
        return False, (res.stderr + res.stdout).strip()[-1500:]
    state = host.run(["systemctl", "is-active", lay.service], timeout=30)  # rc-service on OpenRC (mas.platform)
    if state is not None and not state.ok:  # installed, never started: a reload would do nothing
        host.run(["systemctl", "enable", lay.service], timeout=60)  # two calls: OpenRC has no --now
        host.run(["systemctl", "start", lay.service], timeout=60)
    else:
        host.run(["systemctl", "reload", lay.service], timeout=60)
    return True, ""


def apply(host: Host, app_id: str, content: str | None) -> bool:
    """Write (None: remove) the pool of an app, check, reload. False when the server has no known layout."""
    lay = layout(host)
    if lay is None or not ID_RE.fullmatch(app_id):
        return False
    path = pool_file(lay, app_id)
    old = host.read_text(path)
    if old == content:
        return True
    if content is None:
        host.remove(path)
    else:
        host.write_text(path, content, mode=0o644)
    ok, detail = _test_and_reload(host, lay)
    if not ok:
        if old is None:
            host.remove(path)
        else:
            host.write_text(path, old, mode=0o644)
        raise FpmError(f"PHP-FPM refused the pool of {app_id}, nothing changed:\n{detail}")
    return True
